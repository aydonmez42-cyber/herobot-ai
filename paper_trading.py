import json, os, time
from datetime import datetime, timedelta, timezone
import requests
import pandas as pd

import config as cfg
from indicators import add_indicators
from regime import is_volatile_daily
from tradingview_data import add_close_time
from strategy import long_signal, short_signal, long_conditions, short_conditions
from dashboard import start_dashboard, watchlist_max_symbols
from telegram_notifier import send_message, entry_message, exit_message, daily_report, verify_connection
from state_store import load_state as _load_state, save_state, STATE_FILE, TRADES_FILE
import ai_analyst
import supertrend_signal as sts
import scanner_st15
import auth
import live_trading
import threading

POLL_SECONDS = int(os.environ.get('POLL_SECONDS', '30'))
# The dashboard's own paper account starts at PAPER_ACCOUNT_INITIAL_CAPITAL
# (not the backtest-anchored INITIAL_CAPITAL); a state file that already
# exists on disk keeps its own persisted equity regardless of this value
# (see state_store._defaults) — an admin can reset it from /admin.
STARTING_EQUITY = float(os.environ.get('PAPER_INITIAL_CAPITAL', str(cfg.PAPER_ACCOUNT_INITIAL_CAPITAL)))

# ---------------------------------------------------------------------------
# ENTRY GUARDS — protective locks on NEW entries. They now apply ONLY to LIVE
# (real-money) copies, PER MEMBER (see live_trading.py); the demo/paper account
# trades every signal unprotected (set DEMO_ENTRY_GUARDS=on to bring the old
# demo behaviour back). The BTC lock state itself is still computed here and
# handed to live_trading with every entry signal. Neither touches exits: open
# positions keep being managed by their own SL/TP/trailing logic.
#
#  1) BTC LOCK  — blocks new LONG entries while Bitcoin is falling. Altcoins
#     follow BTC, so a BTC drop turns many "independent" longs into one
#     correlated bet. Triggers on a fast 1h drop or a 4h drop; releases only
#     after a minimum hold time AND once the 4h move has stabilised.
#  2) LOSS BRAKE — if N stop-losses hit within a short window, ALL new
#     entries pause for a few hours (a cluster of stops usually means the
#     market just turned against the whole book).
#  3) DIRECTION LIMIT — cap on how many crypto/stock watchlist positions can
#     be open in the SAME direction at once (generous by default).
#  4) LATE-ENTRY FILTER — skips an entry when price has already run away from
#     the signal (chasing) or moved against it (stale signal).
#  5) BREAK-EVEN STOP — once a position is +BREAKEVEN_ATR in profit its stop
#     moves to entry (+ a small fee buffer) so it can't turn into a full loss.
#  6) EARLY EXIT (default 'log' = observe only) — while the BTC lock is
#     active, closes LONG positions that are already well under water.
#
# Every setting is an environment variable (Railway -> Variables). Each guard
# has a MODE: 'on' (enforce), 'log' (only log what it WOULD have blocked —
# good for trying thresholds safely) or 'off'.
# ---------------------------------------------------------------------------
def _env_float(name, default):
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return float(default)

def _env_mode(name, default='on'):
    v = os.environ.get(name, default).strip().lower()
    return v if v in ('on', 'log', 'off') else default

BTC_LOCK_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
BTC_LOCK_1H_DROP_PCT = _env_float('BTC_LOCK_1H_DROP_PCT', 1.0)     # lock if BTC fell >= this % in ~1h
BTC_LOCK_4H_DROP_PCT = _env_float('BTC_LOCK_4H_DROP_PCT', 2.0)     # ...or >= this % in ~4h
BTC_LOCK_RELEASE_PCT = _env_float('BTC_LOCK_RELEASE_PCT', 0.5)     # release when 4h change is back above -this %
BTC_LOCK_MIN_HOURS = _env_float('BTC_LOCK_MIN_HOURS', 2.0)         # never release before this many hours

# BTC Supertrend lock: while BTC is below its Supertrend on BTC_ST_LOCK_INTERVAL (default
# = the crypto interval, 1h: trend DOWN on the last closed candle, or the live price under
# the line) NO new LONG is opened on any coin. Released only
# when BTC trades above the line AND the closed-candle trend is UP again. Open positions are
# not touched. 'log' only reports it. Independent of DEMO_ENTRY_GUARDS.
BTC_ST_LOCK_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)

LOSS_BRAKE_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
LOSS_BRAKE_STOP_COUNT = int(_env_float('LOSS_BRAKE_STOP_COUNT', 3))      # this many stops...
LOSS_BRAKE_WINDOW_MIN = _env_float('LOSS_BRAKE_WINDOW_MIN', 60)          # ...within this many minutes
LOSS_BRAKE_PAUSE_HOURS = _env_float('LOSS_BRAKE_PAUSE_HOURS', 12)        # ...pauses new entries this long

DIRECTION_LIMIT_MODE = _env_mode('DIRECTION_LIMIT_MODE', 'on')
MAX_SAME_DIRECTION = int(_env_float('MAX_SAME_DIRECTION', 10))     # max simultaneous LONG (and, separately, SHORT) watchlist positions

LATE_ENTRY_MODE = _env_mode('LATE_ENTRY_MODE', 'on')
LATE_ENTRY_CHASE_ATR = _env_float('LATE_ENTRY_CHASE_ATR', 1.5)      # skip if price already ran this many ATR in the signal's favour
LATE_ENTRY_ADVERSE_ATR = _env_float('LATE_ENTRY_ADVERSE_ATR', 1.0)  # skip if price moved this many ATR AGAINST the signal

# Risk/reward tuning ------------------------------------------------------
# Optional Railway overrides of the strategy multipliers (unset = config.py values).
for _n in ('ATR_SL_MULTIPLIER', 'ATR_SHORT_SL_MULTIPLIER', 'ATR_LONG_TP_MULTIPLIER', 'ATR_SHORT_TP_MULTIPLIER'):
    if os.environ.get(_n):
        setattr(cfg, _n, _env_float(_n, getattr(cfg, _n)))
# Per-trade loss cap in USD (demo position size; members' losses scale with their size).
# The stop distance is the smaller of "ATR x multiplier" and "MAX_LOSS_USD / quantity",
# but never tighter than MIN_SL_ATR x ATR (a stop inside normal noise only gets hit at random).
# MAX_LOSS_USD=0 turns the cap off.
MAX_LOSS_USD = _env_float('MAX_LOSS_USD', 60.0)
MIN_SL_ATR = _env_float('MIN_SL_ATR', 1.0)


def _sl_distance(mult, atr, qty):
    d = mult * atr
    if MAX_LOSS_USD > 0 and qty and qty > 0:
        d = min(d, max(MAX_LOSS_USD / qty, MIN_SL_ATR * atr))
    return d


# Time stop: a position that has been open this long WITHOUT being at least
# TIME_STOP_MIN_PNL_USD in profit is closed at the current price (reason TIME_STOP).
# Closed-trade history (Sep-Oct 2026): trades held > 72h lost money overall, the
# profitable ones were almost all closed within 12h. Winners are left alone.
TIME_STOP_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
TIME_STOP_HOURS = _env_float('TIME_STOP_HOURS', 48.0)
TIME_STOP_MIN_PNL_USD = _env_float('TIME_STOP_MIN_PNL_USD', 10.0)

BREAKEVEN_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
BREAKEVEN_ATR = _env_float('BREAKEVEN_ATR', 1.5)                    # move stop to entry once this many ATR in profit
BREAKEVEN_BUFFER_ATR = _env_float('BREAKEVEN_BUFFER_ATR', 0.1)      # ...plus this buffer (covers fees)

# Tiered profit lock (USD, measured on the demo position size).
# Tier 1 is a "double touch" (filters the first noisy spike):
#   1) profit reaches ARM_USD            -> first touch (nothing is closed)
#   2) profit then falls below LOCK_USD  -> dip tolerated, normal SL keeps protecting
#   3) profit reaches ARM_USD again      -> lock armed
#   4) profit falls back to LOCK_USD     -> position closed (reason PROFIT_LOCK)
# Higher tiers ("arm:lock", single touch) engage as soon as the peak profit
# has reached their arm level, and ratchet the lock up: once a position has
# seen 100 it closes at 75, once it has seen 150 it closes at 125.
PROFIT_LOCK_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
PROFIT_LOCK_ARM_USD = _env_float('PROFIT_LOCK_ARM_USD', 60.0)
PROFIT_LOCK_USD = _env_float('PROFIT_LOCK_USD', 42.0)


def _parse_lock_tiers(raw):
    tiers = []
    for part in str(raw or '').split(','):
        try:
            arm, lock = part.strip().split(':')
            arm, lock = float(arm), float(lock)
            if arm > 0 and 0 < lock < arm:
                tiers.append((arm, lock))
        except Exception:
            continue
    return sorted(tiers)


PROFIT_LOCK_TIERS = _parse_lock_tiers(os.environ.get('PROFIT_LOCK_TIERS', '90:65,130:100,180:150'))

EARLY_EXIT_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)              # 'log' = only report what it would close
EARLY_EXIT_LOSS_ATR = _env_float('EARLY_EXIT_LOSS_ATR', 1.5)        # LONG already down this many ATR while BTC lock is active

# [KAPALI / eski ozellik - M15_EXIT_MODE='off'; canli sistem yalnizca 1 saatlik Supertrend kullanir]
# 15-minute reversal exit. The position is opened on a crypto-interval signal, but once it is
# open the 15m chart is watched on CLOSED 15m candles: a LONG is closed when the
# 15m strategy gives SHORT_COUNT SHORT signals in a row (no LONG signal in
# between; a LONG signal resets the count). A SHORT is closed symmetrically on
# LONG signals. Candles without any signal neither count nor reset. The exit is
# taken only after the confirming candle has CLOSED (never on a forming candle),
# and ONLY while the position is at a loss (price beyond the entry).
# 'log' = only report, 'off' = disabled.
M15_EXIT_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
M15_EXIT_COUNT = max(1, int(_env_float('M15_EXIT_COUNT', 2)))

# Trend stop (TREND_SL_INTERVAL, default 4H, closed candles): a LONG is stopped out when the
# Supertrend (scanner_st PERIOD/FACTOR) is DOWN on a closed candle and flipped down AFTER
# the entry; a SHORT symmetrically (Supertrend flipped UP after entry). The former
# "close below EMA50" condition was removed on 2026-11-05. Works as an extra stop in
# front of the far ATR stop. 'log' = only report, 'off' = disabled.
TREND_SL_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
TREND_SL_EMA = int(_env_float('TREND_SL_EMA', 50))

# [KAPALI / eski ozellik - ENTRY_WAIT_MODE='off'; yerini 1 saatlik Supertrend 5 mum onay kurali aldi]
# Entry wait ("Ekle" lock). A coin added from the scanner does NOT open a position
# at once: the signal may be up to an hour old. The bot waits until the last CLOSED
# 15m, 1h and 4h candles all point the trade's way (LONG: close > open), then
# enters (the normal entry guards still apply). The coin is dropped from the
# watchlist when the last ENTRY_WAIT_RED_COUNT closed 1h candles are all against
# the trade, when the crypto-interval signal is gone, or after ENTRY_WAIT_MAX_HOURS.
# 'log' = only report what it would do and enter as before, 'off' = disabled.
ENTRY_WAIT_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
ENTRY_WAIT_MAX_HOURS = _env_float('ENTRY_WAIT_MAX_HOURS', 24)
ENTRY_WAIT_RED_COUNT = max(1, int(_env_float('ENTRY_WAIT_RED_COUNT', 3)))

# Auto add: after every (hourly, 1h-candle) scan the coins that give a LONG signal are added to the
# watchlist by the bot itself (what the "+ Ekle" button did by hand). Each new
# coin then goes through the entry wait above, so a position opens only when the
# 15m / 1h / 4h candles agree. At most AUTO_ADD_MAX_PER_SCAN coins are added per
# scan (best scanner score first, then volume; the quota counts across the
# repeated scans of that candle) and never beyond the watchlist
# limit. Only coins with a full score (CRYPTO_ENTRY_MIN_SCORE, 8/8) are added. Auto-added coins that have no position, are not waiting and no longer
# show a LONG signal are removed again so the list does not fill up.
# 'log' = only report what it would add, 'off' = disabled.
AUTO_ADD_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
AUTO_ADD_MAX_PER_SCAN = max(1, int(_env_float('AUTO_ADD_MAX_PER_SCAN', 10)))
AUTO_ADD_MAX_SCAN_AGE_H = _env_float('AUTO_ADD_MAX_SCAN_AGE_H', 1.5)
# Auto add skips coins already up more than this % in 24h (scanner change_pct): a coin that
# pumped that much is prone to a sharp correction. 0 = no limit. Manual adds are not affected.
AUTO_ADD_MAX_CHANGE_PCT = _env_float('AUTO_ADD_MAX_CHANGE_PCT', 10.0)     # was 20 until 2026-11-08
# ...and coins whose 24h change is below this % (0 = skip every coin that is down on the day).
# Set to -100 to turn the lower limit off.
AUTO_ADD_MIN_CHANGE_PCT = _env_float('AUTO_ADD_MIN_CHANGE_PCT', 0.0)

# --- Entry quality, pullback entry, entry-context log (added 2026-11-08) ---------------------
# Closed-trade review (226 trades, Sep-Oct): win rate 69% but profit factor ~1.0, because the average
# loss (~$103) was twice the average win (~$52) and many stops came within hours of entry (entries
# near a local top). The 8 conditions are all momentum/trend confirmations, so a coin that passes
# them has by construction already moved. The three blocks below address that. Each is switchable
# from Railway; 'log' = only report what it would block, 'off' = disabled.
#
# 1) ENTRY QUALITY (LONG only): a coin is NOT entered while any of these is true at the moment of entry.
#    0 turns a single limit off.
ENTRY_QUALITY_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
ST_MIN_PRICE_USD = _env_float('ST_MIN_PRICE_USD', 0.01)           # bu fiyatin altindaki coinde pozisyon acilmaz (0 = kapali)
ST_MAX_TICK_PCT = _env_float('ST_MAX_TICK_PCT', 0.05)            # tickSize/fiyat (%) bunun ustundeyse pozisyon acilmaz (0 = kapali)
ST_MIN_VOL_USD = _env_float('ST_MIN_VOL_USD', 100000000.0)      # min 24s USDT hacmi (0 = kapali); altindaki coinde pozisyon acilmaz
ENTRY_MAX_CHG24_PCT = _env_float('ENTRY_MAX_CHG24_PCT', 10.0)      # rolling 24h change (%) above this: too late
ENTRY_MAX_EMA_DIST_ATR = _env_float('ENTRY_MAX_EMA_DIST_ATR', 4.0)  # price more than this many ATR above EMA50
ENTRY_MAX_RSI = _env_float('ENTRY_MAX_RSI', 68.0)                   # RSI above this: overbought (strategy hard cap is 72)
ENTRY_MAX_ATR4H_PCT = _env_float('ENTRY_MAX_ATR4H_PCT', 6.0)        # 4h ATR as % of price above this: too wild (micro-cap pumps)
ENTRY_MIN_ATR4H_PCT = _env_float('ENTRY_MIN_ATR4H_PCT', 0.0)        # (off by default; the sample for low-vol coins was small)
ENTRY_MAX_PER_HOUR = int(_env_float('ENTRY_MAX_PER_HOUR', 3))       # at most this many new entries per rolling hour (correlated stop-outs)
# 2) PULLBACK ENTRY (LONG only, coins in the entry wait): after the signal the bot does not buy the
#    high. It waits until price has pulled back PULLBACK_MIN_ATR..PULLBACK_MAX_ATR (15m ATR) from the
#    highest high of the last PULLBACK_LOOKBACK_BARS candles, with the Supertrend still UP, and the last
#    closed 15m/1h/4h candles green (the bounce). While waiting, the full 8/8 signal is no longer
#    required (a pullback naturally weakens momentum indicators); the Supertrend must stay UP. The
#    wait is capped at PULLBACK_WAIT_HOURS.
PULLBACK_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
PULLBACK_MIN_ATR = _env_float('PULLBACK_MIN_ATR', 1.0)
PULLBACK_MAX_ATR = _env_float('PULLBACK_MAX_ATR', 3.0)
PULLBACK_LOOKBACK_BARS = int(_env_float('PULLBACK_LOOKBACK_BARS', 8))
PULLBACK_WAIT_HOURS = _env_float('PULLBACK_WAIT_HOURS', 8.0)
# 3) ENTRY CONTEXT LOG: every watchlist entry appends its features (24h change, RSI, distance to
#    EMA50 / Supertrend, ATR %, pullback depth, ...) to entry_context.csv next to the closed-trades
#    file; join it with closed_trades.csv on symbol + entry_time (analyze_entries.py does that).
CONTEXT_FILE = os.path.join(os.path.dirname(TRADES_FILE) or '.', 'entry_context.csv')
CONTEXT_COLS = ['entry_time', 'symbol', 'side', 'entry_price', 'atr15', 'atr15_pct', 'atr4h_pct', 'chg24_pct',
                'rsi', 'ema_dist_atr', 'st_dist_atr', 'range24_pos', 'pullback_atr', 'btc_st_locked',
                'hour_utc', 'entries_last_hour', 'note']

# A watchlist coin whose position was closed at a LOSS by a stop (ATR stop,
# break-even stop, trailing stop, trend stop) is removed from the watchlist
# ("Deneme İşlemleri") instead of waiting there. The closed trade stays in the
# history. Auto add will not bring the coin back for STOP_REMOVE_COOLDOWN_H hours.
# Skipped while a member still holds a real position in the coin.
STOP_REMOVE_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
STOP_REMOVE_COOLDOWN_H = _env_float('STOP_REMOVE_COOLDOWN_H', 24)
STOP_REMOVE_REASONS = ('ATR_SL', 'BREAKEVEN_SL', 'ATR_TRAILING_SL', 'TREND_SL', 'TIME_STOP')

# Idle coins: a crypto watchlist coin with NO position, not waiting for entry, no
# member holding it live and (after IDLE_REMOVE_MIN_AGE_H hours on the list) a
# signal of NONE is removed - if it was added by auto add (any signal other than
# LONG) or if it already has closed trades. 'log' only reports. Manual coins that
# never traded are left alone.
IDLE_REMOVE_MODE = 'off'  # kaldirildi: sistem yalnizca Supertrend (supertrend_signal.py)
IDLE_REMOVE_MIN_AGE_H = _env_float('IDLE_REMOVE_MIN_AGE_H', 1)
_traded_cache = {'ts': 0.0, 'symbols': set()}

# Demo/paper account: guards OFF by default (all locks and limits are live-only,
# per member). 'on' restores the previous behaviour for the demo as well.
DEMO_ENTRY_GUARDS = os.environ.get('DEMO_ENTRY_GUARDS', 'off').strip().lower() in ('1', 'true', 'yes', 'on')

_btc_cache = {'ts': 0.0, 'data': None}

# --- Crypto timeframe (changed 2026-11-17: 1h candles, hourly scan, 5-candle confirmation; 15m on 11-16, 4h on 11-15) ---
# The live crypto bot (main ETH engine, watchlist coins, scanner) now reads CLOSED candles of
# cfg.CRYPTO_INTERVAL (default 1h; the mode is fixed in code below).
# Things that are deliberately NOT tied to it: the entry-wait 4h check (still a real 4h
# candle), the trend stop (TREND_SL_INTERVAL, default 4h), the BTC 1h/4h drop lock, stocks.
CRYPTO_INTERVAL = (os.environ.get('ST_INTERVAL', '15m').strip() or '15m')    # giris sinyali ve Supertrend stop: 15 dk KAPANMIS mumlar (tarama saat basi)
BTC_REGIME_INTERVAL = (os.environ.get('BTC_REGIME_INTERVAL', '1h').strip() or '1h')   # yalnizca BTC yonu (rejim + yon degisimi korumasi) bu mumla izlenir
_IV_FLOOR = {'15m': '15min', '30m': '30min', '1h': '1h', '2h': '2h', '4h': '4h'}
CRYPTO_ENTRY_MIN_SCORE = int(getattr(cfg, 'CRYPTO_ENTRY_MIN_SCORE', 0) or 0)
SCAN_EVERY_MIN = max(1, int(_env_float('SCANNER_EVERY_MIN', 15)))      # her 15 dk, kapanmis mumlar
BTC_ST_LOCK_INTERVAL = os.environ.get('BTC_ST_LOCK_INTERVAL', CRYPTO_INTERVAL).strip() or CRYPTO_INTERVAL
TREND_SL_INTERVAL = '1h'
_IV_LABEL = {'1m': '1dk', '3m': '3dk', '5m': '5dk', '15m': '15dk', '30m': '30dk', '1h': '1s', '2h': '2s', '4h': '4s', '1d': '1g'}


def iv_label(interval):
    return _IV_LABEL.get(str(interval), str(interval))


def crypto_signals(enriched, i):
    """(go_long, go_short) for a crypto symbol: the strategy's own signal AND at least
    CRYPTO_ENTRY_MIN_SCORE of the 8 conditions (default 8/8)."""
    gl = long_signal(enriched, i, cfg)
    gs = short_signal(enriched, i, cfg)
    if CRYPTO_ENTRY_MIN_SCORE > 0:
        try:
            if gl and sum(1 for _, ok in long_conditions(enriched, i, cfg) if ok) < CRYPTO_ENTRY_MIN_SCORE:
                gl = False
            if gs and sum(1 for _, ok in short_conditions(enriched, i, cfg) if ok) < CRYPTO_ENTRY_MIN_SCORE:
                gs = False
        except Exception as e:
            print(f'SCORE GATE | ERROR (strateji sinyali kullanıldı) | {type(e).__name__}: {e}', flush=True)
    return gl, gs


def next_scan_time(now):
    """Start of the next scheduled scan (a coin dropped now is not re-added before it)."""
    return pd.Timestamp(now).floor(f'{SCAN_EVERY_MIN}min') + pd.Timedelta(minutes=SCAN_EVERY_MIN)


_wait_d4 = {}        # symbol -> closed 4h candles read by _entry_wait_eval (for the 4h ATR %)
_PENDING_CTX = {}    # symbol -> feature dict computed just before enter_symbol (written to entry_context.csv)


def _num(x):
    try:
        v = float(x)
        return v if v == v else None
    except Exception:
        return None


def _wilder_atr(df, n=14):
    h, l, c = df['high'].astype(float), df['low'].astype(float), df['close'].astype(float)
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def _recent_entry_count(state, now, minutes=60):
    ts_now = pd.Timestamp(now)
    if ts_now.tzinfo is None:
        ts_now = ts_now.tz_localize('UTC')
    cut = ts_now - pd.Timedelta(minutes=minutes)
    n = 0
    for s_ in (state.get('entry_times') or []):
        try:
            t = pd.Timestamp(s_)
            if t.tzinfo is None:
                t = t.tz_localize('UTC')
            if t >= cut:
                n += 1
        except Exception:
            pass
    return n


def entry_features(state, symbol, price, latest, df, now=None):
    """Entry-time features of a crypto watchlist coin. `latest` = last CLOSED enriched candle,
    `df` = raw candles incl. the forming one (price = its close). Missing values are None."""
    f = {}
    try:
        atr = _num(latest['atr'])
        f['atr15'] = atr
        f['atr15_pct'] = atr / price * 100.0 if (atr and price) else None
        n = len(df)
        ref = _num(df['close'].iloc[-97]) if n >= 98 else _num(df['close'].iloc[0])
        f['chg24_pct'] = (price / ref - 1.0) * 100.0 if ref else None
        f['rsi'] = _num(latest.get('rsi'))
        ema = _num(latest.get('ema50'))
        stl = _num(latest.get('supertrend'))
        f['ema_dist_atr'] = (price - ema) / atr if (ema is not None and atr) else None
        f['st_dist_atr'] = (price - stl) / atr if (stl is not None and atr) else None
        w = df.iloc[-96:]
        hi24, lo24 = float(w['high'].max()), float(w['low'].min())
        f['range24_pos'] = (price - lo24) / (hi24 - lo24) if hi24 > lo24 else None
        look = df.iloc[-max(1, PULLBACK_LOOKBACK_BARS):]
        f['pullback_atr'] = (float(look['high'].max()) - price) / atr if atr else None
        d4 = _wait_d4.get(symbol)
        f['atr4h_pct'] = None
        if d4 is not None and len(d4) >= 16:
            a4 = _num(_wilder_atr(d4).iloc[-1])
            f['atr4h_pct'] = a4 / price * 100.0 if (a4 and price) else None
        f['btc_st_locked'] = bool(btc_st_locked(state))
        f['entries_last_hour'] = _recent_entry_count(state, now) if now is not None else None
    except Exception as e:
        print(f'ENTRY FEATURES | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
    return f


def entry_quality_check(state, side, f, now):
    """(allowed, [reasons]). Only LONG entries are checked. In 'log' mode the reasons are
    returned but the entry is still allowed."""
    if ENTRY_QUALITY_MODE == 'off' or side != 'LONG':
        return True, []
    why = []

    def over(key, lim):
        v = f.get(key)
        return lim > 0 and v is not None and v > lim
    if over('chg24_pct', ENTRY_MAX_CHG24_PCT):
        why.append(f"24s değişim %{f['chg24_pct']:.1f} (limit %{ENTRY_MAX_CHG24_PCT:g})")
    if over('ema_dist_atr', ENTRY_MAX_EMA_DIST_ATR):
        why.append(f"fiyat EMA50'nin {f['ema_dist_atr']:.1f} ATR üstünde (limit {ENTRY_MAX_EMA_DIST_ATR:g})")
    if over('rsi', ENTRY_MAX_RSI):
        why.append(f"RSI {f['rsi']:.0f} (limit {ENTRY_MAX_RSI:g})")
    if over('atr4h_pct', ENTRY_MAX_ATR4H_PCT):
        why.append(f"4s ATR %{f['atr4h_pct']:.1f} çok oynak (limit %{ENTRY_MAX_ATR4H_PCT:g})")
    if ENTRY_MIN_ATR4H_PCT > 0 and f.get('atr4h_pct') is not None and f['atr4h_pct'] < ENTRY_MIN_ATR4H_PCT:
        why.append(f"4s ATR %{f['atr4h_pct']:.1f} çok düşük (alt limit %{ENTRY_MIN_ATR4H_PCT:g})")
    if ENTRY_MAX_PER_HOUR > 0:
        k = _recent_entry_count(state, now)
        if k >= ENTRY_MAX_PER_HOUR:
            why.append(f'son 1 saatte {k} giriş açıldı (limit {ENTRY_MAX_PER_HOUR})')
    return (not why) or ENTRY_QUALITY_MODE == 'log', why


def quality_gate(state, symbol, side, latest, df, now, quiet=False):
    """Computes the entry features, applies the quality limits and remembers the features for
    the entry-context log. Returns (allowed, reason_text)."""
    global LAST_BLOCK_CODES
    if side != 'LONG':
        return True, None
    f = entry_features(state, symbol, float(df.iloc[-1]['close']), latest, df, now)
    ok, why = entry_quality_check(state, side, f, now)
    _PENDING_CTX[symbol] = f
    if why and not quiet:
        print(f"ENTRY QUALITY {'(log modu, engellenmedi)' if ok else 'BLOCKED'} | LONG {symbol} | " + ' + '.join(why), flush=True)
    if not ok:
        LAST_BLOCK_CODES = ['ENTRY_QUALITY']
        return False, ' + '.join(why)
    return True, None


def log_entry_context(symbol, side, price, now, f):
    try:
        row = {c: None for c in CONTEXT_COLS}
        row.update({k: (round(v, 4) if isinstance(v, float) else v) for k, v in (f or {}).items() if k in CONTEXT_COLS})
        row.update({'entry_time': now.isoformat(), 'symbol': symbol, 'side': side, 'entry_price': price,
                    'hour_utc': pd.Timestamp(now).hour,
                    'note': '' if f else 'no-features'})
        exists = os.path.exists(CONTEXT_FILE)
        pd.DataFrame([row], columns=CONTEXT_COLS).to_csv(CONTEXT_FILE, mode='a', header=not exists, index=False)
    except Exception as e:
        print(f'ENTRY CONTEXT | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)


REJECT_FILE = os.path.join(os.path.dirname(TRADES_FILE) or '.', 'rejected_signals.csv')
REJECT_COLS = ['logged_at', 'symbol', 'source', 'side', 'kind', 'signal_time', 'price', 'level', 'stop_dist_pct',
               'age_bars', 'volume_24h_m', 'reason_code', 'reason']


def log_rejected(state, symbol, src, sig, price, why, volume=None):
    """Reddedilen giris sinyalini rejected_signals.csv'ye yazar (ayni sinyal+neden saatlik taramada tekrar yazilmaz).
    Sonradan 'filtre kazandirdi mi kaybettirdi mi' analizi icin: sinyal zamani + fiyat + neden."""
    try:
        code = str(why or '').split('(')[0].strip() or 'UNKNOWN'
        key = f"{symbol}|{src}|{sig.get('side')}|{sig.get('signal_time')}|{code}"
        seen = state.setdefault('rej_seen', {})
        if key in seen:
            return
        seen[key] = 1
        if len(seen) > 4000:
            for k in list(seen.keys())[:1500]:
                seen.pop(k, None)
        lvl = sig.get('level') or sig.get('st')
        try:
            sd = round(abs(float(price) - float(lvl)) / float(price) * 100.0, 2) if (lvl and price) else None
        except Exception:
            sd = None
        row = {'logged_at': pd.Timestamp.utcnow().isoformat(), 'symbol': symbol, 'source': src, 'side': sig.get('side'),
               'kind': sig.get('kind'), 'signal_time': str(sig.get('signal_time')), 'price': price, 'level': lvl,
               'stop_dist_pct': sd, 'age_bars': sig.get('age_bars'),
               'volume_24h_m': (round(float(volume) / 1e6, 1) if volume else None),
               'reason_code': code, 'reason': str(why)}
        exists = os.path.exists(REJECT_FILE)
        pd.DataFrame([row], columns=REJECT_COLS).to_csv(REJECT_FILE, mode='a', header=not exists, index=False)
    except Exception as e:
        print(f'REJECT LOG | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)


def watchlist_sizing_mode():
    """'dynamic' (risk bazli, varsayilan) | 'fixed' (sabit USD). Admin panelinden degistirilir."""
    try:
        return auth.get_watchlist_settings().get('sizing_mode') or 'dynamic'
    except Exception:
        return 'dynamic'


def st_notional(state, open_notional, price, level):
    """(nominal_usd, neden). Sabit modda panelde girilen tutar aynen kullanilir; dinamik modda risk bazli boyut."""
    if watchlist_sizing_mode() == 'fixed':
        return float(watchlist_position_usd()), None
    return sts.position_notional(state.get('equity'), open_notional, price, level, watchlist_position_usd())


def watchlist_position_usd():
    """The USD notional sized into each watchlist ('+ Ekle') paper trade.
    Admin-editable from /admin (persisted in auth.WATCHLIST_SETTINGS_FILE);
    falls back to cfg.WATCHLIST_POSITION_USD if never set."""
    try:
        v = auth.get_watchlist_settings().get('position_usd')
        return float(v) if v else cfg.WATCHLIST_POSITION_USD
    except Exception:
        return cfg.WATCHLIST_POSITION_USD

USD_M_URL = 'https://fapi.binance.com/fapi/v1/klines'
COIN_M_URL = 'https://dapi.binance.com/dapi/v1/klines'


def load_state():
    return _load_state(STARTING_EQUITY)


def fetch(symbol, market_type, limit=250, interval=None):
    url = COIN_M_URL if market_type == 'COIN_M' else USD_M_URL
    use_interval = interval or cfg.INTERVAL
    r = requests.get(url, params={'symbol': symbol, 'interval': use_interval, 'limit': limit}, timeout=20)
    r.raise_for_status()
    data = r.json()
    cols = ['open_time','open','high','low','close','volume','close_time','quote_volume','trades','taker_buy_base','taker_buy_quote','ignore']
    df = pd.DataFrame(data, columns=cols)
    for c in ['open','high','low','close','volume','quote_volume']:
        df[c] = pd.to_numeric(df[c], errors='coerce')
    df['open_time'] = pd.to_datetime(df['open_time'], unit='ms', utc=True)
    df['close_time'] = pd.to_datetime(df['close_time'], unit='ms', utc=True)
    return df


_kline_cache = {}


def fetch_cached(symbol, market_type, interval, limit):
    """Binance klines with far fewer requests (the bot was hitting HTTP 429).
    - Daily ('1d') candles: fetched once per UTC day per symbol; the strategy
      only uses fully closed daily candles, which cannot change intraday. If a
      refresh fails, the previous copy is used instead of skipping the coin.
    - Intraday candles: the full history is fetched only when a new candle has
      started; in between, only the last 2 candles are requested (the forming
      candle drives stops / current price) and merged into the cached history.
    Signals and indicators are computed on exactly the same data as before."""
    key = (symbol, market_type, interval)
    now = pd.Timestamp.now(tz='UTC')
    c = _kline_cache.get(key)
    if interval == '1d':
        today = now.date()
        if c and c['day'] == today:
            return c['df'].copy()
        try:
            df = fetch(symbol, market_type, limit, interval=interval)
        except Exception:
            if c:
                return c['df'].copy()
            raise
        _kline_cache[key] = {'day': today, 'df': df}
        return df.copy()
    if c is not None and now < c['df'].iloc[-1]['close_time']:
        tail = fetch(symbol, market_type, 2, interval=interval)
        df = c['df']
        df = df[df['open_time'] < tail.iloc[0]['open_time']]
        df = pd.concat([df, tail], ignore_index=True)
        if len(df) > limit:
            df = df.iloc[-limit:].reset_index(drop=True)
        c['df'] = df
        return df.copy()
    df = fetch(symbol, market_type, limit, interval=interval)
    _kline_cache[key] = {'df': df}
    return df.copy()


def log_trade(t):
    exists = os.path.exists(TRADES_FILE)
    pd.DataFrame([t]).to_csv(TRADES_FILE, mode='a', header=not exists, index=False)


def exec_price(raw, side):
    return raw * (1 + cfg.SLIPPAGE_RATE) if side == 'BUY' else raw * (1 - cfg.SLIPPAGE_RATE)


def close_price(raw, side):
    # side is the position side being closed: LONG sells, SHORT buys
    return exec_price(raw, 'SELL' if side == 'LONG' else 'BUY')


def fee(notional):
    return abs(notional) * cfg.FEE_RATE


# ---------------------------------------------------------------------------
# Entry guards (BTC lock + loss brake)
# ---------------------------------------------------------------------------

def _parse_iso(s):
    dt = datetime.fromisoformat(str(s).replace('Z', '+00:00'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def btc_snapshot(force=False):
    """BTCUSDT price + ~1h and ~4h % change from 15-minute klines (the last
    candle is still forming, so its close is the current price). Cached for
    60s so the 30s polling loop makes at most one extra request per minute.
    Returns None if Binance can't be reached — callers must fail OPEN."""
    now = time.time()
    if not force and _btc_cache['data'] and now - _btc_cache['ts'] < 60:
        return _btc_cache['data']
    try:
        df = fetch('BTCUSDT', 'USD_M', 20, interval='15m')
        closes = df['close'].astype(float).tolist()
        price = closes[-1]
        data = {
            'price': price,
            'change_1h': (price / closes[-5] - 1) * 100,    # 4 candles back ~ 1h
            'change_4h': (price / closes[-17] - 1) * 100,   # 16 candles back ~ 4h
        }
    except Exception as e:
        print(f'BTC LOCK | fetch ERROR | {type(e).__name__}: {e}', flush=True)
        return None
    _btc_cache['ts'] = now
    _btc_cache['data'] = data
    return data


def update_btc_lock(state, now):
    """Re-evaluates the BTC lock once per polling cycle and stores it in
    state['btc_lock']. Admin Telegram message on every lock/release."""
    if BTC_LOCK_MODE == 'off':
        state.pop('btc_lock', None)
        return
    snap = btc_snapshot()
    lock = state.get('btc_lock') or {'active': False}
    if snap is None:
        return  # keep the last known state; never block (or release) on missing data
    c1, c4, px = snap['change_1h'], snap['change_4h'], snap['price']
    lock['change_1h'] = round(c1, 2); lock['change_4h'] = round(c4, 2); lock['price'] = round(px, 2)
    lock['checked_at'] = now.isoformat()
    lock['enforced'] = (BTC_LOCK_MODE == 'on')
    triggered = c1 <= -BTC_LOCK_1H_DROP_PCT or c4 <= -BTC_LOCK_4H_DROP_PCT
    if not lock.get('active'):
        if triggered:
            lock['active'] = True
            lock['since'] = now.isoformat()
            lock['reason'] = f'BTC 1s {c1:+.2f}% / 4s {c4:+.2f}%'
            print(f"BTC LOCK | ACTIVATED ({BTC_LOCK_MODE}) | {lock['reason']} | BTC={px:,.0f}", flush=True)
            try:
                send_message(f"🔒 BTC KİLİDİ AÇILDI\n\n{lock['reason']} | BTC {px:,.0f}\n"
                             + ('Yeni LONG girişleri durduruldu (açık pozisyonlar yönetilmeye devam eder).' if BTC_LOCK_MODE == 'on'
                                else 'TEST MODU: sadece loglanıyor, giriş engellenmiyor.'))
            except Exception:
                pass
    else:
        held_h = (now - _parse_iso(lock.get('since', now.isoformat()))).total_seconds() / 3600
        if held_h >= BTC_LOCK_MIN_HOURS and c4 > -BTC_LOCK_RELEASE_PCT and not triggered:
            lock['active'] = False
            lock['released_at'] = now.isoformat()
            print(f"BTC LOCK | RELEASED | BTC 1s {c1:+.2f}% / 4s {c4:+.2f}% | held {held_h:.1f}h", flush=True)
            try:
                send_message(f"🔓 BTC KİLİDİ KALKTI\n\nBTC 1s {c1:+.2f}% / 4s {c4:+.2f}% | {held_h:.1f} saat sürdü.\nYeni LONG girişleri tekrar serbest.")
            except Exception:
                pass
    state['btc_lock'] = lock


def _btc_st_state(state):
    return state.get('btc_st') or {}


def btc_st_locked(state):
    """True while new LONG entries are blocked by the BTC Supertrend lock."""
    return BTC_ST_LOCK_MODE == 'on' and bool(_btc_st_state(state).get('locked'))


def update_btc_st_lock(state, now):
    """Once per polling cycle: BTC Supertrend on BTC_ST_LOCK_INTERVAL (closed candles) + live price.
    locked = trend DOWN, or live price below the line. If data can't be read the
    previous state is kept (never released on missing data)."""
    if BTC_ST_LOCK_MODE == 'off':
        state.pop('btc_st', None)
        return
    try:
        from scanner_st import supertrend
        df = fetch_cached('BTCUSDT', 'USD_M', BTC_ST_LOCK_INTERVAL, 300)
        closed = df.iloc[:-1].reset_index(drop=True)
        if len(closed) < 60:
            return
        up, line = supertrend(closed)
        last_up, last_line = bool(up[-1]), float(line[-1])
        if last_line != last_line:          # NaN
            return
        snap = btc_snapshot()
        px = float(snap['price']) if snap else float(df.iloc[-1]['close'])
    except Exception as e:
        if type(e).__name__ != 'BinanceCooldown':
            print(f'BTC ST LOCK | ERROR | {type(e).__name__}: {e}', flush=True)
        return
    prev = state.get('btc_st') or {}
    was = prev.get('locked')
    locked = (not last_up) or (px < last_line)
    _l = iv_label(BTC_ST_LOCK_INTERVAL)
    if not last_up:
        why = f'BTC {_l} Supertrend aşağı (kırmızı)'
    elif px < last_line:
        why = f'BTC fiyatı {_l} Supertrend çizgisinin altında'
    else:
        why = f'BTC {_l} Supertrend üstünde ve yeşil'
    rec = {'locked': locked, 'trend': 'UP' if last_up else 'DOWN', 'line': round(last_line, 2),
           'price': round(px, 2), 'reason': why, 'checked_at': now.isoformat(),
           'enforced': BTC_ST_LOCK_MODE == 'on', 'since': prev.get('since') if was == locked else now.isoformat()}
    state['btc_st'] = rec
    if was is None and not locked:
        print(f'BTC ST LOCK | açılış durumu: serbest | {why} | BTC={px:,.0f} çizgi={last_line:,.0f}', flush=True)
    elif was is not None and was != locked or (was is None and locked):
        word = 'KİLİTLENDİ' if locked else 'SERBEST'
        print(f'BTC ST LOCK | {word} ({BTC_ST_LOCK_MODE}) | {why} | BTC={px:,.0f} çizgi={last_line:,.0f}', flush=True)
        try:
            if locked:
                send_message(f"🔒 BTC SUPERTREND KİLİDİ\n\n{why}\nBTC {px:,.0f} | çizgi {last_line:,.0f}\n"
                             + ('Hiçbir coinde yeni LONG açılmayacak (açık pozisyonlar yönetilmeye devam eder).' if BTC_ST_LOCK_MODE == 'on'
                                else 'TEST MODU: sadece loglanıyor.'))
            else:
                send_message(f"🔓 BTC SUPERTREND KİLİDİ KALKTI\n\n{why}\nBTC {px:,.0f} | çizgi {last_line:,.0f}\nYeni LONG girişleri tekrar serbest.")
        except Exception:
            pass


def brake_active(state, now):
    lb = state.get('loss_brake') or {}
    try:
        return bool(lb.get('until')) and _parse_iso(lb['until']) > now
    except Exception:
        return False


def record_stop_and_maybe_brake(state, now):
    """Called when a crypto watchlist position closes at a LOSS via a stop.
    N such stops within the window start a pause on all new entries."""
    if LOSS_BRAKE_MODE == 'off' or not DEMO_ENTRY_GUARDS:
        return  # the loss brake is per-member and live-only now (live_trading.py)
    cutoff = now - timedelta(hours=24)
    stops = [t for t in state.get('recent_stops', []) if _parse_iso(t) >= cutoff]
    stops.append(now.isoformat())
    state['recent_stops'] = stops
    window_start = now - timedelta(minutes=LOSS_BRAKE_WINDOW_MIN)
    n = sum(1 for t in stops if _parse_iso(t) >= window_start)
    if n >= LOSS_BRAKE_STOP_COUNT and not brake_active(state, now):
        until = now + timedelta(hours=LOSS_BRAKE_PAUSE_HOURS)
        state['loss_brake'] = {'until': until.isoformat(), 'triggered_at': now.isoformat(),
                               'stops': n, 'enforced': LOSS_BRAKE_MODE == 'on'}
        print(f'LOSS BRAKE | TRIGGERED ({LOSS_BRAKE_MODE}) | {n} stops in {LOSS_BRAKE_WINDOW_MIN:.0f} min | new entries paused until {until.isoformat()}', flush=True)
        try:
            send_message(f"⛔ ZARAR FRENİ DEVREDE\n\n{LOSS_BRAKE_WINDOW_MIN:.0f} dakika içinde {n} stop oldu.\n"
                         + (f"Yeni girişler {LOSS_BRAKE_PAUSE_HOURS:g} saat durduruldu." if LOSS_BRAKE_MODE == 'on'
                            else 'TEST MODU: sadece loglanıyor, giriş engellenmiyor.'))
        except Exception:
            pass


LAST_BLOCK_CODES = []   # guard names behind the most recent block (read right after entry_guard_check)


def entry_guard_check(state, symbol, side, now, signal_close=None, atr=None, current_price=None, skip_direction_limit=False, quiet=False):
    """Returns (allowed, reason). Fails OPEN on any internal error so a bug
    here can never stop the trading loop."""
    global LAST_BLOCK_CODES
    LAST_BLOCK_CODES = []
    if side == 'LONG' and BTC_ST_LOCK_MODE != 'off':
        _bs = _btc_st_state(state)
        if _bs.get('locked'):
            _txt = f"BTC Supertrend kilidi ({_bs.get('reason', '')})"
            if BTC_ST_LOCK_MODE == 'on':
                LAST_BLOCK_CODES = ['BTC_ST_LOCK']
                if not quiet:
                    print(f'ENTRY BLOCKED | LONG {symbol} | {_txt}', flush=True)
                return False, _txt
            if not quiet:
                print(f'ENTRY GUARD (log modu, engellenmedi) | LONG {symbol} | {_txt}', flush=True)
    if not DEMO_ENTRY_GUARDS:
        return True, None  # demo trades every signal; guards are enforced per member on the live copy
    try:
        hits = []  # (guard_name, mode, text)
        if LOSS_BRAKE_MODE != 'off' and brake_active(state, now):
            until = (state.get('loss_brake') or {}).get('until', '')
            hits.append(('LOSS_BRAKE', LOSS_BRAKE_MODE, f'zarar freni aktif (bitiş {until})'))
        if side == 'LONG' and BTC_LOCK_MODE != 'off':
            lock = state.get('btc_lock') or {}
            if lock.get('active'):
                hits.append(('BTC_LOCK', BTC_LOCK_MODE, f"BTC kilidi aktif ({lock.get('reason', '')})"))
        if DIRECTION_LIMIT_MODE != 'off' and not skip_direction_limit:
            same = sum(1 for p in (state.get('positions') or {}).values() if p.get('side') == side)
            if same >= MAX_SAME_DIRECTION:
                hits.append(('DIRECTION_LIMIT', DIRECTION_LIMIT_MODE, f'aynı yönde {same} açık {side} var (limit {MAX_SAME_DIRECTION})'))
        if LATE_ENTRY_MODE != 'off' and signal_close and atr and current_price:
            move = (current_price - signal_close) / atr if side == 'LONG' else (signal_close - current_price) / atr
            if move > LATE_ENTRY_CHASE_ATR:
                hits.append(('LATE_ENTRY', LATE_ENTRY_MODE, f'fiyat sinyalden {move:.1f} ATR uzaklaştı (kovalama)'))
            elif move < -LATE_ENTRY_ADVERSE_ATR:
                hits.append(('LATE_ENTRY', LATE_ENTRY_MODE, f'fiyat sinyalin tersine {abs(move):.1f} ATR gitti (sinyal bayatladı)'))
        if not hits:
            return True, None
        enforcing = [h for h in hits if h[1] == 'on']
        text = ' + '.join(h[2] for h in hits)
        if enforcing:
            LAST_BLOCK_CODES = [h[0] for h in enforcing]
            if not quiet:
                print(f'ENTRY BLOCKED | {side} {symbol} | {text}', flush=True)
            return False, text
        if not quiet:
            print(f'ENTRY GUARD (log modu, engellenmedi) | {side} {symbol} | {text}', flush=True)
        return True, None
    except Exception as e:
        print(f'ENTRY GUARD | ERROR (fail-open) | {type(e).__name__}: {e}', flush=True)
        return True, None


def check_early_exit(state, symbol, price, now):
    """While the BTC lock is active, closes a LONG watchlist position that is
    already down EARLY_EXIT_LOSS_ATR (well before its far-away ATR stop).
    'log' mode only reports it (once per position). Returns True if closed."""
    if EARLY_EXIT_MODE == 'off':
        return False
    p = (state.get('positions') or {}).get(symbol)
    if not p or p.get('side') != 'LONG':
        return False
    if not (state.get('btc_lock') or {}).get('active'):
        return False
    atr = float(p.get('atr') or 0)
    if atr <= 0:
        return False
    loss_atr = (float(p['entry_price']) - price) / atr
    if loss_atr < EARLY_EXIT_LOSS_ATR:
        return False
    if EARLY_EXIT_MODE == 'log':
        if not p.get('early_exit_logged'):
            p['early_exit_logged'] = True
            print(f'EARLY EXIT (log modu, kapatılmadı) | LONG {symbol} | BTC kilidi aktif, pozisyon {loss_atr:.1f} ATR zararda', flush=True)
        return False
    print(f'EARLY EXIT | LONG {symbol} | BTC kilidi aktif, pozisyon {loss_atr:.1f} ATR zararda -> kapatılıyor', flush=True)
    exit_symbol_position(state, symbol, price, 'EARLY_EXIT_BTC', now, live_eligible=True)
    return True


def check_m15_reversal_exit(state, symbol, now):
    """Closes a watchlist crypto position when the 15m chart reverses against
    it (see M15_EXIT_MODE). Looks at 15m data only once per closed 15m candle
    (one klines request per open position per 15 minutes). Returns True if the
    position was closed."""
    if M15_EXIT_MODE == 'off':
        return False
    p = (state.get('positions') or {}).get(symbol)
    if not p or p.get('side') not in ('LONG', 'SHORT') or p.get('source') == 'restored_live':
        return False
    now_ts = pd.Timestamp(now)
    if now_ts.tzinfo is None:
        now_ts = now_ts.tz_localize('UTC')
    boundary = now_ts.floor('15min').isoformat()
    if p.get('m15_boundary') == boundary:
        return False                       # this 15m candle was already evaluated
    df = fetch(symbol, 'USD_M', 300, interval='15m')
    closed = df[df['close_time'] < now_ts].copy()
    if len(closed) < 120:
        return False
    entry_ts = pd.Timestamp(p['entry_time'])
    if entry_ts.tzinfo is None:
        entry_ts = entry_ts.tz_localize('UTC')
    last_seen = pd.Timestamp(p['m15_last_close']) if p.get('m15_last_close') else None
    enriched = add_indicators(closed, cfg)
    against = 'SHORT' if p['side'] == 'LONG' else 'LONG'
    count = int(p.get('m15_against') or 0)
    for i in range(max(0, len(enriched) - 8), len(enriched)):
        ct = enriched.iloc[i]['close_time']
        if ct <= entry_ts or (last_seen is not None and ct <= last_seen):
            continue                       # before the entry, or already counted
        gl, gs = long_signal(enriched, i, cfg), short_signal(enriched, i, cfg)
        sig = 'LONG' if (gl and not gs) else ('SHORT' if (gs and not gl) else None)
        if sig == against:
            count += 1
            print(f'M15 | {p["side"]} {symbol} | {ct.isoformat()[:16]} UTC kapanışında 15dk {against} sinyali ({count}/{M15_EXIT_COUNT})', flush=True)
        elif sig == p['side']:
            if count:
                print(f'M15 | {p["side"]} {symbol} | {ct.isoformat()[:16]} UTC kapanışında 15dk {sig} sinyali, sayaç sıfırlandı', flush=True)
            count = 0
            p.pop('m15_logged', None)
        p['m15_last_close'] = ct.isoformat()
    p['m15_against'] = count
    p['m15_boundary'] = boundary
    if count < M15_EXIT_COUNT:
        return False
    # Armed: enough opposite signals. Only a position that is currently at a
    # LOSS is closed; a profitable one is left to TP / trailing / profit lock
    # and is closed here as soon as it slips into loss while still armed.
    px = float(df.iloc[-1]['close'])
    entry = float(p['entry_price'])
    in_loss = px < entry if p['side'] == 'LONG' else px > entry
    if not in_loss:
        return False
    if M15_EXIT_MODE == 'log':
        if not p.get('m15_logged'):
            p['m15_logged'] = True
            print(f'M15 EXIT (log modu, kapatılmadı) | {p["side"]} {symbol} | {count} ters 15dk sinyal + zararda ({px:.6f} / giriş {entry:.6f})', flush=True)
        return False
    print(f'M15 EXIT | {p["side"]} {symbol} | {count} ters 15dk sinyal (mum kapanışı) + pozisyon zararda -> kapatılıyor @ {px:.6f} (giriş {entry:.6f})', flush=True)
    exit_symbol_position(state, symbol, px, 'EXIT_15M_SIGNAL', now, live_eligible=True)
    return True


def check_trend_stop(state, symbol, closed, now, price):
    """See TREND_SL_MODE. Uses closed candles of TREND_SL_INTERVAL (`closed` is only used when
    that equals the strategy timeframe). Evaluated once per newly closed candle."""
    if TREND_SL_MODE == 'off':
        return False
    p = (state.get('positions') or {}).get(symbol)
    if not p or p.get('side') not in ('LONG', 'SHORT') or p.get('source') == 'restored_live':
        return False
    if TREND_SL_INTERVAL != CRYPTO_INTERVAL:
        # The trend stop keeps its own timeframe (default 1h, same as the crypto interval).
        # Skip the request when the newest closed candle of that timeframe was already seen.
        _now = pd.Timestamp(now)
        if _now.tzinfo is None:
            _now = _now.tz_localize('UTC')
        _exp = (_now.floor(TREND_SL_INTERVAL) - pd.Timedelta(milliseconds=1)).isoformat()
        if p.get('trend_sl_last') == _exp:
            return False
        closed = fetch_cached(symbol, 'USD_M', TREND_SL_INTERVAL, 300).iloc[:-1].copy()
    if len(closed) < 60:
        return False
    last_ct = closed.iloc[-1]['close_time']
    if p.get('trend_sl_last') == last_ct.isoformat():
        return False                       # this candle was already evaluated
    p['trend_sl_last'] = last_ct.isoformat()
    entry_ts = pd.Timestamp(p['entry_time'])
    if entry_ts.tzinfo is None:
        entry_ts = entry_ts.tz_localize('UTC')
    if last_ct <= entry_ts:
        return False                       # candle closed before the entry
    import scanner_st
    c = closed.reset_index(drop=True)
    up, line = scanner_st.supertrend(c, scanner_st.PERIOD, scanner_st.FACTOR)
    last = len(c) - 1
    if pd.isna(line[last]):
        return False
    j = last
    while j > 0 and up[j - 1] == up[last] and not pd.isna(line[j - 1]):
        j -= 1
    flip_ct = c.iloc[j]['close_time']      # candle on which the current Supertrend trend began
    close = float(c.iloc[-1]['close'])
    # EMA condition removed (2026-11-05): the Supertrend flip alone is the signal.
    if p['side'] == 'LONG':
        hit = not up[last]
    else:
        hit = bool(up[last])
    if not (hit and flip_ct > entry_ts):
        return False
    msg = (f'{p["side"]} {symbol} | {iv_label(TREND_SL_INTERVAL)} mum kapanışı {close:.6f} | '
           f'Supertrend({scanner_st.PERIOD}-{scanner_st.FACTOR:g}) {"aşağı" if p["side"]=="LONG" else "yukarı"} kırıldı')
    if TREND_SL_MODE == 'log':
        if not p.get('trend_sl_logged'):
            p['trend_sl_logged'] = True
            print(f'TREND SL (log modu, kapatılmadı) | {msg}', flush=True)
        return False
    print(f'TREND SL | {msg} -> kapatılıyor @ {price:.6f}', flush=True)
    exit_symbol_position(state, symbol, price, 'TREND_SL', now, live_eligible=True)
    return True


def _entry_wait_eval(symbol, side, closed4, now):
    """({'15m': bool, '1h': bool, '4h': bool}, trailing count of closed 1h
    candles against the trade) from the last CLOSED candles."""
    now_ts = pd.Timestamp(now)
    if now_ts.tzinfo is None:
        now_ts = now_ts.tz_localize('UTC')

    def with_trade(row):
        o, c = float(row['open']), float(row['close'])
        return c > o if side == 'LONG' else c < o

    tf = {}
    d15 = fetch(symbol, 'USD_M', 5, interval='15m')
    d15 = d15[d15['close_time'] < now_ts]
    tf['15m'] = bool(len(d15)) and with_trade(d15.iloc[-1])
    d1h = fetch(symbol, 'USD_M', 8, interval='1h')
    d1h = d1h[d1h['close_time'] < now_ts].reset_index(drop=True)
    tf['1h'] = bool(len(d1h)) and with_trade(d1h.iloc[-1])
    if CRYPTO_INTERVAL == '4h':
        c4 = closed4
    else:
        d4 = fetch(symbol, 'USD_M', 40, interval='4h')
        c4 = d4[d4['close_time'] < now_ts].reset_index(drop=True)
    _wait_d4[symbol] = c4
    tf['4h'] = bool(len(c4)) and with_trade(c4.iloc[-1])
    streak = 0
    for k in range(len(d1h) - 1, -1, -1):
        row = d1h.iloc[k]
        o, c = float(row['open']), float(row['close'])
        against = c < o if side == 'LONG' else c > o
        if not against:
            break
        streak += 1
    return tf, streak


def _drop_from_watchlist(state, symbol, why):
    for k in ('watchlist', 'watchlist_signals', 'entry_blocked', 'symbol_last_closed', 'entry_wait'):
        (state.get(k) or {}).pop(symbol, None)
    # auto add must not bring it straight back within the same scan period
    try:
        until = next_scan_time(pd.Timestamp.now(tz='UTC'))
        state.setdefault('auto_add_block', {})[symbol] = until.isoformat()
    except Exception:
        pass
    print(f'ENTRY WAIT | {symbol} izleme listesinden çıkarıldı: {why}', flush=True)
    try:
        send_message(f'⏳ {symbol} giriş beklemesi sona erdi, izleme listesinden çıkarıldı: {why}')
    except Exception:
        pass


def process_entry_wait(state, symbol, rec, closed4, latest, df, go_long, go_short, blocked, now):
    """One evaluation of a coin waiting for entry (see ENTRY_WAIT_MODE).
    Candle data is re-read once per 15 minutes. Returns nothing; the coin ends up
    entered (position opened), dropped from the watchlist, or still waiting.

    LONG with PULLBACK_MODE='on': the coin is valid while the Supertrend stays UP (not the full 8/8
    signal) and is entered only after a pullback of PULLBACK_MIN_ATR..PULLBACK_MAX_ATR from the recent
    high, then the entry quality limits (ENTRY_QUALITY_MODE) and the entry guards apply."""
    side = rec['side']
    pbm = PULLBACK_MODE if side == 'LONG' else 'off'
    wanted = None if blocked else ('LONG' if (go_long and not go_short) else ('SHORT' if (go_short and not go_long) else None))
    if pbm == 'on':
        if blocked or not bool(latest.get('supertrend_bullish', False)):
            return _drop_from_watchlist(state, symbol, f'{iv_label(CRYPTO_INTERVAL)} Supertrend yükselişi bozuldu')
    elif wanted != side:
        return _drop_from_watchlist(state, symbol, f'{iv_label(CRYPTO_INTERVAL)} {side} sinyali artık geçerli değil')
    since = pd.Timestamp(rec['since'])
    if since.tzinfo is None:
        since = since.tz_localize('UTC')
    now_ts = pd.Timestamp(now)
    if now_ts.tzinfo is None:
        now_ts = now_ts.tz_localize('UTC')
    max_h = min(ENTRY_WAIT_MAX_HOURS, PULLBACK_WAIT_HOURS) if pbm == 'on' else ENTRY_WAIT_MAX_HOURS
    if (now_ts - since).total_seconds() / 3600.0 > max_h:
        return _drop_from_watchlist(state, symbol, f'{max_h:g} saat içinde uygun giriş oluşmadı')
    boundary = now_ts.floor('15min').isoformat()
    if rec.get('boundary') == boundary:
        return
    tf, streak = _entry_wait_eval(symbol, side, closed4, now)
    rec['boundary'] = boundary
    rec['tf'] = tf
    rec['streak'] = streak
    if streak >= ENTRY_WAIT_RED_COUNT:
        return _drop_from_watchlist(state, symbol, f'üst üste {streak} adet 1s mum ters yönde kapandı')
    if not all(tf.values()):
        if not rec.get('logged_wait'):
            rec['logged_wait'] = True
            print(f'ENTRY WAIT | {side} {symbol} | giriş bekliyor: 15dk={tf["15m"]} 1s={tf["1h"]} 4s={tf["4h"]}', flush=True)
        return
    cur_px = float(df.iloc[-1]['close'])
    feats = entry_features(state, symbol, cur_px, latest, df, now) if side == 'LONG' else {}
    if pbm != 'off':
        pa = feats.get('pullback_atr')
        pb_ok = pa is not None and PULLBACK_MIN_ATR <= pa <= PULLBACK_MAX_ATR
        rec['pullback_atr'] = round(pa, 2) if pa is not None else None
        if not pb_ok:
            note = (f'pullback bekleniyor: geri çekilme {pa:.1f} ATR (hedef {PULLBACK_MIN_ATR:g}-{PULLBACK_MAX_ATR:g})'
                    if pa is not None else 'pullback hesaplanamadı')
            if rec.get('last_note') != note[:22]:
                rec['last_note'] = note[:22]
                print(f'ENTRY WAIT {"" if pbm == "on" else "(log modu) "}| LONG {symbol} | {note}', flush=True)
            if pbm == 'on':
                rec['blocked'] = note
                return
    q_ok, q_why = entry_quality_check(state, side, feats, now)
    if q_why:
        txt = ' + '.join(q_why)
        if rec.get('last_q') != txt:
            rec['last_q'] = txt
            print(f"ENTRY QUALITY {'(log modu, engellenmedi)' if q_ok else 'BLOCKED'} | LONG {symbol} | {txt}", flush=True)
        if not q_ok:
            rec['blocked'] = txt
            return
    # A pullback entry is by definition BELOW the signal candle's close: the late-entry guards (demo and
    # per-member live) must not read that as a stale signal, so the signal reference is the entry price.
    sig_row = latest
    if pbm == 'on':
        sig_row = latest.copy()
        sig_row['close'] = cur_px
    sig_close = float(sig_row['close']); sig_atr = float(sig_row['atr'])
    allowed, why = entry_guard_check(state, symbol, side, now, sig_close, sig_atr, cur_px, quiet=True)
    if not allowed:
        rec['blocked'] = why
        return
    px = exec_price(cur_px, 'BUY' if side == 'LONG' else 'SELL')
    state.get('entry_wait', {}).pop(symbol, None)
    _PENDING_CTX[symbol] = feats
    print(f'ENTRY WAIT | {side} {symbol} | 15dk/1s/4s uyumlu' + (f', pullback {rec.get("pullback_atr")} ATR' if pbm != 'off' else '') + ', pozisyon açılıyor', flush=True)
    enter_symbol(state, symbol, side, px, sig_row, now, live_eligible=True)


def _traded_symbols():
    """Symbols that have at least one closed trade (cached 5 min)."""
    if time.time() - _traded_cache['ts'] < 300:
        return _traded_cache['symbols']
    syms = set()
    try:
        if os.path.exists(TRADES_FILE):
            # tolerant read: the history file may have grown columns over time (ragged rows)
            df_t = pd.read_csv(TRADES_FILE, engine='python', on_bad_lines='skip')
            syms = set(df_t['symbol'].dropna().astype(str)) if 'symbol' in df_t.columns else set()
    except Exception as e:
        print(f'IDLE REMOVE | trade history read failed: {type(e).__name__}: {e}', flush=True)
        return _traded_cache['symbols']
    _traded_cache.update(ts=time.time(), symbols=syms)
    return syms


_idle_diag = {'ts': 0.0}


def prune_idle_watchlist(state, now):
    """See IDLE_REMOVE_MODE (and the auto-added rule below). Every 10 minutes a line
    lists the NONE coins that were kept and why, so a coin that "never goes away"
    can be explained from the log."""
    if IDLE_REMOVE_MODE == 'off' and AUTO_ADD_MODE != 'on':
        return
    wl = state.get('watchlist') or {}
    positions = state.get('positions') or {}
    waits = state.get('entry_wait') or {}
    signals = state.get('watchlist_signals') or {}
    try:
        holders = live_trading.get_open_live_holders()
    except Exception as e:
        print(f'IDLE REMOVE | ERROR | canlı pozisyon listesi okunamadı: {type(e).__name__}: {e}', flush=True)
        return
    traded = None
    kept = []
    for sym, w in list(wl.items()):
        final = (signals.get(sym) or {}).get('final')
        if w.get('market') != 'crypto':
            continue
        if sym in positions:
            if final == 'NONE':
                kept.append(f'{sym}: pozisyon açık')
            continue
        if sym in waits:
            # Safety net for a coin still waiting to enter (no position yet): if its latest
            # signal is no longer the side it was added for, drop it. process_entry_wait
            # does the same on every cycle; this covers cycles it could not run (e.g. after
            # Binance 429 cooldowns).
            wside = (waits.get(sym) or {}).get('side')
            if wside and final and final != wside:
                _drop_from_watchlist(state, sym, f'{iv_label(CRYPTO_INTERVAL)} {wside} sinyali artık geçerli değil (şu an {final})')
            continue
        if sym in holders:
            if final == 'NONE':
                kept.append(f'{sym}: üyenin canlı pozisyonu açık')
            continue
        if not final:
            kept.append(f'{sym}: sinyal bilgisi yok')
            continue
        try:
            added = pd.Timestamp(w.get('added_at'))
            if added.tzinfo is None:
                added = added.tz_localize('UTC')
            if (pd.Timestamp(now) - added).total_seconds() < IDLE_REMOVE_MIN_AGE_H * 3600:
                if final == 'NONE':
                    kept.append(f'{sym}: listede 1 saatten az')
                continue                   # too fresh to judge
        except Exception:
            kept.append(f'{sym}: eklenme zamanı okunamadı ({w.get("added_at")})')
            continue
        why = None
        if w.get('auto_added') and final != 'LONG' and AUTO_ADD_MODE == 'on':
            why = f'otomatik eklenmişti, sinyal artık {final}'
        elif final == 'NONE' and IDLE_REMOVE_MODE != 'off':
            if traded is None:
                traded = _traded_symbols()
            if sym in traded or w.get('traded'):
                why = 'işlem geçmişi var, pozisyon yok ve sinyal NONE'
            else:
                kept.append(f'{sym}: işlem geçmişi yok (elle eklenmiş)')
        if not why:
            continue
        if IDLE_REMOVE_MODE == 'log' and not w.get('auto_added'):
            if not w.get('idle_logged'):
                w['idle_logged'] = True
                print(f'IDLE REMOVE (log modu, silinmedi) | {sym}: {why}', flush=True)
            continue
        for k in ('watchlist', 'watchlist_signals', 'entry_blocked', 'symbol_last_closed', 'entry_wait'):
            (state.get(k) or {}).pop(sym, None)
        state.setdefault('auto_add_block', {})[sym] = next_scan_time(now).isoformat()
        print(f'IDLE REMOVE | {sym} izleme listesinden çıkarıldı: {why}', flush=True)
    if kept and time.time() - _idle_diag['ts'] > 600:
        _idle_diag['ts'] = time.time()
        print('IDLE REMOVE | NONE olup listede kalanlar -> ' + ' | '.join(kept[:25]), flush=True)


def auto_add_from_scanner(state, now):
    """See AUTO_ADD_MODE. Called once per bot cycle; acts once per finished scheduled (hourly) scan."""
    if AUTO_ADD_MODE == 'off':
        return
    wl = state.setdefault('watchlist', {})
    positions = state.get('positions') or {}
    waits = state.get('entry_wait') or {}
    # add LONG coins of a newly finished scan
    import scanner as _scanner
    snap = _scanner.snapshot()
    if snap.get('status') != 'READY':
        return
    if snap.get('aligned') is False:
        return          # a manual mid-hour scan: auto add only trusts the scheduled, clock-aligned scan
    scan_id = str(snap.get('last_scan_candle') or '')
    if not scan_id:
        return
    first_look = state.get('auto_add_scan') != scan_id
    if first_look:
        state['auto_add_scan'] = scan_id
        state['auto_add_count'] = 0
        try:
            ts = pd.Timestamp(snap['last_scan_candle'], unit='ms', tz='UTC') if scan_id.isdigit() else pd.Timestamp(scan_id)
            if ts.tzinfo is None:
                ts = ts.tz_localize('UTC')
            if (pd.Timestamp(now) - ts).total_seconds() / 3600.0 > AUTO_ADD_MAX_SCAN_AGE_H:
                state['auto_add_count'] = AUTO_ADD_MAX_PER_SCAN   # stale scan (e.g. after a restart): wait for the next candle
                return
        except Exception:
            pass
    if btc_st_locked(state):
        if state.get('auto_add_btc_note') != scan_id:
            state['auto_add_btc_note'] = scan_id
            print('AUTO ADD | BTC Supertrend kilidi aktif, bu taramada otomatik ekleme bekletiliyor', flush=True)
        return
    remaining = AUTO_ADD_MAX_PER_SCAN - int(state.get('auto_add_count') or 0)
    if remaining <= 0 and not first_look:
        return
    # Expired cooldowns are dropped; the scan of one candle is re-read every cycle
    # (the scanner repeats it, and a first pass can be partial after Binance 429s),
    # so coins missed the first time are picked up by a later pass.
    blocked_until = state.setdefault('auto_add_block', {})
    for k, v in list(blocked_until.items()):
        try:
            if pd.Timestamp(now) > pd.Timestamp(v).tz_convert('UTC'):
                blocked_until.pop(k, None)
        except Exception:
            blocked_until.pop(k, None)
    # Only rows computed on the latest candle count: after a 429 the scanner keeps the
    # PREVIOUS result of a coin it could not refresh (an old candle's LONG).
    longs = [r for r in (snap.get('results') or [])
             if r.get('signal') == 'LONG' and (not r.get('candle_time') or str(r.get('candle_time')) == scan_id)
             and float(r.get('score') or 0) >= CRYPTO_ENTRY_MIN_SCORE]
    pumped = []
    if AUTO_ADD_MAX_CHANGE_PCT > 0 or AUTO_ADD_MIN_CHANGE_PCT > -100:
        def _chg(r):
            try:
                return float(r.get('change_pct'))
            except Exception:
                return None
        pumped = [r['symbol'] for r in longs if _chg(r) is not None and (
            (AUTO_ADD_MAX_CHANGE_PCT > 0 and _chg(r) > AUTO_ADD_MAX_CHANGE_PCT)
            or (AUTO_ADD_MIN_CHANGE_PCT > -100 and _chg(r) < AUTO_ADD_MIN_CHANGE_PCT))]
        longs = [r for r in longs if r['symbol'] not in pumped]
    longs.sort(key=lambda r: (float(r.get('score') or 0), float(r.get('volume') or 0)), reverse=True)
    free = max(0, int(watchlist_max_symbols()) - len(wl))
    picked = [r['symbol'] for r in longs if r.get('symbol') and r['symbol'] not in wl and r['symbol'] not in positions
              and r['symbol'] not in blocked_until]
    take = picked[:max(0, min(remaining, free))]
    if first_look or take:
        print(f'AUTO ADD | tarama {scan_id}: {len(longs)} LONG ({CRYPTO_ENTRY_MIN_SCORE}/8), {len(picked)} yeni aday, {free} boş yer, kota {max(0, remaining)} -> {len(take)} eklenecek'
              f'{" (log modu, eklenmedi)" if AUTO_ADD_MODE == "log" else ""}: {", ".join(take)}'
              + (f' | 24s değişimi %{AUTO_ADD_MIN_CHANGE_PCT:g}..%{AUTO_ADD_MAX_CHANGE_PCT:g} dışında kaldığı için atlanan: ' + ", ".join(pumped) if pumped else ''), flush=True)
    if AUTO_ADD_MODE != 'on' or not take:
        return
    for sym in take:
        wl[sym] = {'market': 'crypto', 'added_at': now.isoformat(), 'added_signal': 'LONG', 'auto_added': True}
    state['auto_add_count'] = int(state.get('auto_add_count') or 0) + len(take)
    try:
        send_message(f'🤖 {iv_label(CRYPTO_INTERVAL)} mum taramasından otomatik eklenen LONG coinler (giriş bekleme kilidiyle): ' + ', '.join(take) + TG_DISCLAIMER)
    except Exception:
        pass


def live_guard_ctx(state, signal_row, price):
    """Dynamic inputs the PER-MEMBER live guards need (BTC lock state, the
    signal bar's close and ATR for the late-entry filter). Thresholds/modes are
    read from the same environment variables inside live_trading.py."""
    try:
        lock = state.get('btc_lock') or {}
        _st_lock = btc_st_locked(state)
        return {
            'btc_lock_active': False,   # BTC kilidi kaldirildi
            'btc_lock_reason': ('BTC Supertrend kilidi' if _st_lock else lock.get('reason')),
            'signal_close': float(signal_row['close']), 'atr': float(signal_row['atr']), 'price': float(price),
        }
    except Exception:
        return None


def enter(state, position, price, signal_row, now):
    side = position
    atr = float(signal_row['atr'])
    if side == 'LONG':
        symbol = cfg.LONG_SYMBOL
        sl = price - cfg.ATR_SL_MULTIPLIER * atr
        tp = price + cfg.ATR_LONG_TP_MULTIPLIER * atr
    else:
        symbol = cfg.SHORT_SYMBOL
        sl = price + cfg.ATR_SHORT_SL_MULTIPLIER * atr
        tp = price - cfg.ATR_SHORT_TP_MULTIPLIER * atr
    state['position'] = {
        'side': side, 'symbol': symbol, 'qty_eth': cfg.POSITION_QTY_ETH,
        'entry_price': price, 'entry_time': now.isoformat(),
        'signal_time': signal_row['close_time'].isoformat(), 'atr': atr,
        'sl': sl, 'tp': tp, 'trail_active': False, 'trail_stop': None,
        'highest_high': price, 'lowest_low': price,
        'entry_fee': fee(price * cfg.POSITION_QTY_ETH),
    }
    state['equity'] -= state['position']['entry_fee']
    save_state(state)
    send_message(entry_message(state['position']))
    print(f"PAPER ENTRY | {side} {symbol} | price={price:.4f} | ATR={atr:.4f} | SL={sl:.4f} | TP={tp:.4f}", flush=True)
    # PHASE 2 — mirror this exact signal as a real order for every user who
    # has live trading turned on for their own Binance account. Always uses
    # the single USDT-margined main symbol (cfg.SIGNAL_SYMBOL) for live,
    # regardless of which contract (COIN-M/USD-M) the paper engine itself
    # used for this side — see binance_live.py's module docstring for why.
    # Wrapped so a live-trading failure can never break the paper engine.
    try:
        live_trading.on_entry_signal(cfg.SIGNAL_SYMBOL, side, price, source='eth_bot', guard_ctx=live_guard_ctx(state, signal_row, price))
    except Exception as e:
        print(f'LIVE | ERROR | {type(e).__name__}: {e}', flush=True)


def exit_position(state, raw_price, reason, event_time):
    p = state['position']
    side = p['side']
    price = close_price(raw_price, side)
    qty = p['qty_eth']
    gross = (price - p['entry_price']) * qty if side == 'LONG' else (p['entry_price'] - price) * qty
    exit_fee = fee(price * qty)
    net = gross - exit_fee - p['entry_fee']
    state['equity'] += gross - exit_fee
    trade = {
        'signal_time': p['signal_time'], 'entry_time': p['entry_time'], 'exit_time': event_time.isoformat(),
        'side': side, 'symbol': p['symbol'], 'qty_eth': qty, 'entry_price': p['entry_price'],
        'exit_price': price, 'atr': p['atr'], 'sl': p['sl'], 'tp': p['tp'],
        'trail_active': p['trail_active'], 'trail_stop': p['trail_stop'],
        'gross_pnl': gross, 'fees': p['entry_fee'] + exit_fee, 'net_pnl': net, 'reason': reason,
        'equity_after': state['equity']
    }
    log_trade(trade)
    print(f"PAPER EXIT  | {side} {p['symbol']} | reason={reason} | price={price:.4f} | net={net:.2f} | equity={state['equity']:.2f}", flush=True)
    send_message(exit_message(trade))
    state['position'] = None
    save_state(state)
    try:
        live_trading.on_exit_signal(cfg.SIGNAL_SYMBOL, side, price, reason, source='eth_bot')
    except Exception as e:
        print(f'LIVE | ERROR | {type(e).__name__}: {e}', flush=True)


def process_intrabar(state, long_candle, short_candle, now):
    p = state['position']
    if not p:
        return False
    candle = long_candle if p['side'] == 'LONG' else short_candle
    high, low = float(candle['high']), float(candle['low'])
    entry, atr = p['entry_price'], p['atr']

    # Existing stops/TP have priority. If both hit in the same candle, SL first.
    if p['side'] == 'LONG':
        stop = p['trail_stop'] if p['trail_active'] and p['trail_stop'] is not None else p['sl']
        if low <= stop:
            exit_position(state, stop, 'ATR_TRAILING_SL' if p['trail_active'] else 'ATR_SL', now)
            return True
        if cfg.USE_ATR_TP and high >= p['tp']:
            exit_position(state, p['tp'], 'ATR_TP', now)
            return True
        if cfg.USE_ATR_TRAILING:
            if high >= entry + cfg.ATR_TRAIL_ACTIVATION * atr:
                if not p['trail_active']:
                    p['trail_active'] = True
                    p['highest_high'] = high
                    p['trail_stop'] = high - cfg.ATR_TRAIL_MULTIPLIER * atr
                else:
                    p['highest_high'] = max(p['highest_high'], high)
                    p['trail_stop'] = max(p['trail_stop'], p['highest_high'] - cfg.ATR_TRAIL_MULTIPLIER * atr)
    else:
        stop = p['trail_stop'] if p['trail_active'] and p['trail_stop'] is not None else p['sl']
        if high >= stop:
            exit_position(state, stop, 'ATR_TRAILING_SL' if p['trail_active'] else 'ATR_SL', now)
            return True
        if cfg.USE_ATR_TP and low <= p['tp']:
            exit_position(state, p['tp'], 'ATR_TP', now)
            return True
        if cfg.USE_ATR_TRAILING:
            if low <= entry - cfg.ATR_TRAIL_ACTIVATION * atr:
                if not p['trail_active']:
                    p['trail_active'] = True
                    p['lowest_low'] = low
                    p['trail_stop'] = low + cfg.ATR_TRAIL_MULTIPLIER * atr
                else:
                    p['lowest_low'] = min(p['lowest_low'], low)
                    p['trail_stop'] = min(p['trail_stop'], p['lowest_low'] + cfg.ATR_TRAIL_MULTIPLIER * atr)
    save_state(state)
    return False


def enter_symbol(state, symbol, side, price, signal_row, now, live_eligible=False):
    """Same entry logic as enter(), generalized to any watchlist symbol and
    sized in USD notional (watchlist_position_usd(), admin-editable — falls
    back to cfg.WATCHLIST_POSITION_USD) instead of a fixed coin quantity,
    since watchlist symbols can have wildly different prices.

    live_eligible=True only for Binance-tradable crypto watchlist symbols
    (see run_watchlist_symbol); US-stock/BIST watchlist symbols are never
    live-tradable through this bot and must never reach live_trading.py."""
    atr_val = float(signal_row['atr'])
    qty = (watchlist_position_usd() / price) if price else 0.0
    if side == 'LONG':
        sl = price - _sl_distance(cfg.ATR_SL_MULTIPLIER, atr_val, qty)
        tp = price + cfg.ATR_LONG_TP_MULTIPLIER * atr_val
    else:
        sl = price + _sl_distance(cfg.ATR_SHORT_SL_MULTIPLIER, atr_val, qty)
        tp = price - cfg.ATR_SHORT_TP_MULTIPLIER * atr_val
    pos = {
        'side': side, 'symbol': symbol, 'qty_eth': qty,
        'entry_price': price, 'entry_time': now.isoformat(),
        'signal_time': signal_row['close_time'].isoformat(), 'atr': atr_val,
        'sl': sl, 'tp': tp, 'trail_active': False, 'trail_stop': None,
        'highest_high': price, 'lowest_low': price,
        'entry_fee': fee(price * qty), 'source': 'watchlist',
    }
    state.setdefault('positions', {})[symbol] = pos
    state['equity'] -= pos['entry_fee']
    _et = state.setdefault('entry_times', [])
    _et.append(now.isoformat())
    state['entry_times'] = _et[-60:]
    log_entry_context(symbol, side, price, now, _PENDING_CTX.pop(symbol, None))
    save_state(state)
    send_message(entry_message(pos))
    print(f"WATCHLIST ENTRY | {side} {symbol} | price={price:.6f} | ATR={atr_val:.6f} | SL={sl:.6f} | TP={tp:.6f}", flush=True)
    if live_eligible:
        try:
            live_trading.on_entry_signal(symbol, side, price, source='watchlist', guard_ctx=live_guard_ctx(state, signal_row, price))
        except Exception as e:
            print(f'LIVE | ERROR | {type(e).__name__}: {e}', flush=True)


def exit_symbol_position(state, symbol, raw_price, reason, event_time, live_eligible=False):
    p = state['positions'][symbol]
    side = p['side']
    price = close_price(raw_price, side)
    qty = p['qty_eth']
    if p.get('source') == 'restored_live':
        # Bu pozisyon yeni bir islem degil: canli pozisyonun korumasi icin yeniden kurulmus bir muhasebe kaydi.
        # Kapanis kayda/bakiyeye YAZILMAZ (aksi halde ayni pozisyon tekrar tekrar kapanmis gorunur), sadece canli kapanis denenir.
        print(f"WATCHLIST EXIT  | {side} {symbol} | reason={reason} | price={price:.6f} | restored_live: kayit/bakiye yazilmadi, canli kapanis denenecek", flush=True)
        state['positions'].pop(symbol, None)
        state.setdefault('restore_block', {})[symbol] = (pd.Timestamp(event_time) + pd.Timedelta(minutes=RESTORE_COOLDOWN_MIN)).isoformat()
        save_state(state)
        if live_eligible:
            try:
                live_trading.on_exit_signal(symbol, side, price, reason, source='watchlist')
            except Exception as e:
                print(f'LIVE | ERROR | {type(e).__name__}: {e}', flush=True)
        return
    gross = (price - p['entry_price']) * qty if side == 'LONG' else (p['entry_price'] - price) * qty
    exit_fee = fee(price * qty)
    net = gross - exit_fee - p['entry_fee']
    state['equity'] += gross - exit_fee
    trade = {
        'signal_time': p['signal_time'], 'entry_time': p['entry_time'], 'exit_time': event_time.isoformat(),
        'side': side, 'symbol': symbol, 'qty_eth': qty, 'entry_price': p['entry_price'],
        'exit_price': price, 'atr': p['atr'], 'sl': p['sl'], 'tp': p['tp'],
        'trail_active': p['trail_active'], 'trail_stop': p['trail_stop'],
        'gross_pnl': gross, 'fees': p['entry_fee'] + exit_fee, 'net_pnl': net, 'reason': reason,
        'equity_after': state['equity'],
    }
    log_trade(trade)
    print(f"WATCHLIST EXIT  | {side} {symbol} | reason={reason} | price={price:.6f} | net={net:.2f} | equity={state['equity']:.2f}", flush=True)
    send_message(st_exit_message(trade, manual=bool(p.get('manual'))) if reason in _ST_REASON.values() else exit_message(trade))
    state['positions'].pop(symbol, None)
    if symbol in (state.get('watchlist') or {}):
        state['watchlist'][symbol]['traded'] = True      # the coin has a closed trade now (idle remove uses this)
    # Loss brake bookkeeping: a crypto watchlist position that closed at a
    # LOSS via a stop counts toward the "N stops in a short window" trigger.
    if live_eligible and net < 0 and reason in ('ATR_SL', 'ATR_TRAILING_SL'):
        try:
            record_stop_and_maybe_brake(state, event_time)
        except Exception as e:
            print(f'LOSS BRAKE | ERROR | {type(e).__name__}: {e}', flush=True)
    save_state(state)
    if live_eligible:
        try:
            live_trading.on_exit_signal(symbol, side, price, reason, source='watchlist')
        except Exception as e:
            print(f'LIVE | ERROR | {type(e).__name__}: {e}', flush=True)
    if live_eligible and STOP_REMOVE_MODE != 'off' and net < 0 and reason in STOP_REMOVE_REASONS:
        try:
            if live_trading.get_open_live_holders().get(symbol):
                print(f'STOP REMOVE | {symbol} listede bırakıldı: bir üyenin canlı pozisyonu hâlâ açık', flush=True)
            elif STOP_REMOVE_MODE == 'log':
                print(f'STOP REMOVE (log modu, silinmedi) | {symbol} zararla {reason} ile kapandı', flush=True)
            else:
                for k in ('watchlist', 'watchlist_signals', 'entry_blocked', 'symbol_last_closed', 'entry_wait'):
                    (state.get(k) or {}).pop(symbol, None)
                state.setdefault('auto_add_block', {})[symbol] = (pd.Timestamp(event_time) + pd.Timedelta(hours=STOP_REMOVE_COOLDOWN_H)).isoformat()
                save_state(state)
                print(f'STOP REMOVE | {symbol} zararla {reason} ile kapandı, izleme listesinden silindi', flush=True)
        except Exception as e:
            print(f'STOP REMOVE | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)


def _stop_reason(p):
    if p['trail_active']:
        return 'ATR_TRAILING_SL'
    return 'BREAKEVEN_SL' if p.get('be_active') else 'ATR_SL'


def _time_stop_step(state, symbol, p, last, now, live_eligible):
    """Close a position that has been open TIME_STOP_HOURS without reaching
    TIME_STOP_MIN_PNL_USD of profit. Returns True if it closed."""
    if TIME_STOP_MODE == 'off' or p.get('source') == 'restored_live':
        return False
    qty = p.get('qty_eth') or 0.0
    if qty <= 0:
        return False
    try:
        opened = pd.Timestamp(p['entry_time'])
        if opened.tzinfo is None:
            opened = opened.tz_localize('UTC')
        held_h = (pd.Timestamp(now) - opened).total_seconds() / 3600.0
    except Exception:
        return False
    if held_h < TIME_STOP_HOURS:
        return False
    entry = p['entry_price']
    pnl = (last - entry) * qty if p['side'] == 'LONG' else (entry - last) * qty
    if pnl >= TIME_STOP_MIN_PNL_USD:
        return False
    if TIME_STOP_MODE == 'log':
        if not p.get('time_stop_logged'):
            p['time_stop_logged'] = True
            print(f"TIME STOP (log modu, kapatılmadı) | {symbol} | {held_h:.0f} saat, kâr ${pnl:.1f}", flush=True)
        return False
    print(f"TIME STOP | {symbol} | {held_h:.0f} saattir açık, kâr ${pnl:.1f} < ${TIME_STOP_MIN_PNL_USD:.0f} -> kapat", flush=True)
    exit_symbol_position(state, symbol, last, 'TIME_STOP', now, live_eligible=live_eligible)
    return True


def _profit_lock_step(state, symbol, p, last, now, live_eligible):
    """Tiered profit lock. Uses the CURRENT price (not candle high/low, whose
    order inside the candle is unknown). Returns True if it closed."""
    if PROFIT_LOCK_MODE != 'on' or p.get('source') == 'restored_live':
        return False
    qty = p.get('qty_eth') or 0.0
    if qty <= 0:
        return False
    entry = p['entry_price']
    pnl = (last - entry) * qty if p['side'] == 'LONG' else (entry - last) * qty
    peak = max(float(p.get('pl_peak') or 0.0), pnl)
    p['pl_peak'] = peak
    # Higher tiers: lock = highest tier already reached (single touch).
    tier_lock = None
    for arm, lock in PROFIT_LOCK_TIERS:
        if peak >= arm:
            tier_lock = lock
    if tier_lock is not None:
        if pnl <= tier_lock:
            p['pl_stage'] = 4
            print(f"PROFIT LOCK | {symbol} | tepe ${peak:.1f}, ${tier_lock:.0f} kilidine düştü (${pnl:.1f}) -> kapat", flush=True)
            exit_symbol_position(state, symbol, last, 'PROFIT_LOCK', now, live_eligible=live_eligible)
            return True
        return False   # never True here: True means "position was closed"
    # Tier 1: double touch.
    stage = int(p.get('pl_stage') or 0)
    if stage == 0 and pnl >= PROFIT_LOCK_ARM_USD:
        stage = 1
        print(f"PROFIT LOCK | {symbol} | 1. dokunuş (${pnl:.1f})", flush=True)
    elif stage == 1 and pnl < PROFIT_LOCK_USD:
        stage = 2
        print(f"PROFIT LOCK | {symbol} | ${PROFIT_LOCK_USD:.0f} altına düştü (${pnl:.1f}), normal SL beklenir", flush=True)
    elif stage == 2 and pnl >= PROFIT_LOCK_ARM_USD:
        stage = 3
        print(f"PROFIT LOCK | {symbol} | 2. dokunuş (${pnl:.1f}), kilit aktif", flush=True)
    elif stage == 3 and pnl <= PROFIT_LOCK_USD:
        p['pl_stage'] = 4
        exit_symbol_position(state, symbol, last, 'PROFIT_LOCK', now, live_eligible=live_eligible)
        return True
    if stage != int(p.get('pl_stage') or 0):
        p['pl_stage'] = stage
    return False


def process_intrabar_symbol(state, symbol, candle, now, live_eligible=False):
    p = state.get('positions', {}).get(symbol)
    if not p:
        return False
    high, low = float(candle['high']), float(candle['low'])
    last = float(candle['close'])
    entry, atr_val = p['entry_price'], p['atr']
    # The forming candle's high/low may have printed BEFORE this position was
    # opened (e.g. a coin added mid-candle after a pump: the candle low is far
    # below the entry). Those extremes are not part of the trade and used to
    # trigger phantom stop-outs seconds after entry. While the candle started
    # before the entry, only prices actually seen since entry count.
    try:
        _opened = pd.Timestamp(p['entry_time'])
        if _opened.tzinfo is None:
            _opened = _opened.tz_localize('UTC')
        if pd.Timestamp(candle['open_time']) < _opened:
            p['seen_high'] = max(float(p.get('seen_high') or last), last)
            p['seen_low'] = min(float(p.get('seen_low') or last), last)
            high, low = p['seen_high'], p['seen_low']
    except Exception:
        pass
    # Safety net: a take-profit must sit on the PROFIT side of the entry. A TP on
    # the losing side would "take profit" at a loss (labelled ATR_TP), so repair it.
    if p['side'] == 'LONG' and p.get('tp') is not None and p['tp'] <= entry:
        p['tp'] = entry + cfg.ATR_LONG_TP_MULTIPLIER * atr_val
        print(f"TP REPAIR | LONG {symbol} | TP girişin altındaydı, yeniden hesaplandı -> {p['tp']:.6f}", flush=True)
    elif p['side'] == 'SHORT' and p.get('tp') is not None and p['tp'] >= entry:
        p['tp'] = entry - cfg.ATR_SHORT_TP_MULTIPLIER * atr_val
        print(f"TP REPAIR | SHORT {symbol} | TP girişin üstündeydi, yeniden hesaplandı -> {p['tp']:.6f}", flush=True)
    # Once the break-even stop is armed it is checked against the CURRENT
    # price, not the forming candle's low: that low may have printed before
    # the move that armed the stop, and a phantom exit would close a winner.
    be_on = bool(p.get('be_active')) and not p['trail_active']
    if p['side'] == 'LONG':
        stop = p['trail_stop'] if p['trail_active'] and p['trail_stop'] is not None else p['sl']
        if (last if be_on else low) <= stop:
            exit_symbol_position(state, symbol, stop, _stop_reason(p), now, live_eligible=live_eligible)
            return True
        if cfg.USE_ATR_TP and high >= p['tp']:
            exit_symbol_position(state, symbol, p['tp'], 'ATR_TP', now, live_eligible=live_eligible)
            return True
        if BREAKEVEN_MODE == 'on' and not p['trail_active'] and not p.get('be_active') and high >= entry + BREAKEVEN_ATR * atr_val:
            p['be_active'] = True
            p['sl'] = max(p['sl'], entry + BREAKEVEN_BUFFER_ATR * atr_val)
            print(f"BREAKEVEN | LONG {symbol} | stop girişe çekildi -> {p['sl']:.6f}", flush=True)
        if cfg.USE_ATR_TRAILING and high >= entry + cfg.ATR_TRAIL_ACTIVATION * atr_val:
            if not p['trail_active']:
                p['trail_active'] = True
                p['highest_high'] = high
                p['trail_stop'] = high - cfg.ATR_TRAIL_MULTIPLIER * atr_val
            else:
                p['highest_high'] = max(p['highest_high'], high)
                p['trail_stop'] = max(p['trail_stop'], p['highest_high'] - cfg.ATR_TRAIL_MULTIPLIER * atr_val)
    else:
        stop = p['trail_stop'] if p['trail_active'] and p['trail_stop'] is not None else p['sl']
        if (last if be_on else high) >= stop:
            exit_symbol_position(state, symbol, stop, _stop_reason(p), now, live_eligible=live_eligible)
            return True
        if cfg.USE_ATR_TP and low <= p['tp']:
            exit_symbol_position(state, symbol, p['tp'], 'ATR_TP', now, live_eligible=live_eligible)
            return True
        if BREAKEVEN_MODE == 'on' and not p['trail_active'] and not p.get('be_active') and low <= entry - BREAKEVEN_ATR * atr_val:
            p['be_active'] = True
            p['sl'] = min(p['sl'], entry - BREAKEVEN_BUFFER_ATR * atr_val)
            print(f"BREAKEVEN | SHORT {symbol} | stop girişe çekildi -> {p['sl']:.6f}", flush=True)
        if cfg.USE_ATR_TRAILING and low <= entry - cfg.ATR_TRAIL_ACTIVATION * atr_val:
            if not p['trail_active']:
                p['trail_active'] = True
                p['lowest_low'] = low
                p['trail_stop'] = low + cfg.ATR_TRAIL_MULTIPLIER * atr_val
            else:
                p['lowest_low'] = min(p['lowest_low'], low)
                p['trail_stop'] = min(p['trail_stop'], p['lowest_low'] + cfg.ATR_TRAIL_MULTIPLIER * atr_val)
    if _profit_lock_step(state, symbol, p, last, now, live_eligible):
        return True
    if _time_stop_step(state, symbol, p, last, now, live_eligible):
        return True
    save_state(state)
    return False


RESTORE_COOLDOWN_MIN = _env_float('LIVE_RESTORE_COOLDOWN_MIN', 30.0)


def restore_orphaned_live_positions(state, now):
    """A member's REAL Binance position is only ever managed (stop / take
    profit / trailing / exit signal) through the demo position of the same
    coin. If that demo position is gone (coin removed from the watchlist,
    state reset...), or lost its SL/TP, the real position would sit on
    Binance unprotected. Re-create the demo position so protection resumes:
    side and entry come from the real position, ATR / SL / TP are recomputed
    with the normal strategy multipliers. If price already ran through the
    entry-based stop, the stop is re-based on the current price instead of
    closing a position that was left unprotected through no fault of its own.
    Entry fee is 0 and equity untouched: this is bookkeeping, not a new trade."""
    try:
        holders_by_symbol = live_trading.get_open_live_holders()
    except Exception as e:
        print(f'LIVE RESTORE | ERROR | {type(e).__name__}: {e}', flush=True)
        return
    for symbol, holders in holders_by_symbol.items():
        existing = state.get('positions', {}).get(symbol)
        if existing and existing.get('sl') is not None and existing.get('tp') is not None:
            continue  # protected already
        try:
            _blk = (state.get('restore_block') or {}).get(symbol)
            if _blk and pd.Timestamp(now) < pd.Timestamp(_blk):
                continue  # yakin zamanda kapandi (canli kapanis basarisiz olmus olabilir): her turda yeniden kurma
        except Exception:
            pass
        sides = [h['side'] for h in holders if h.get('side') in ('LONG', 'SHORT')]
        if not sides:
            continue
        side = max(set(sides), key=sides.count)
        same = [h for h in holders if h.get('side') == side and h.get('entry_price', 0) > 0]
        if not same:
            continue
        if existing and existing.get('side') != side:
            continue  # conflicting demo position: do not touch it
        entry = sum(h['entry_price'] for h in same) / len(same)
        entry_time = min((h.get('entry_time') or now.isoformat()) for h in same)
        try:
            df = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
            enriched = add_indicators(df.iloc[:-1].copy(), cfg)
            atr_val = float(enriched.iloc[-1]['atr'])
            sig_time = enriched.iloc[-1]['close_time'].isoformat()
            cur = float(df.iloc[-1]['close'])
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                print('LIVE RESTORE | Binance bekleme süresi aktif, geri yükleme sonraki tura bırakıldı', flush=True)
                return
            print(f'LIVE RESTORE | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
            continue
        if not atr_val or atr_val != atr_val:
            continue
        r_qty = (existing or {}).get('qty_eth') or ((watchlist_position_usd() / entry) if entry else 0.0)
        if side == 'LONG':
            d = _sl_distance(cfg.ATR_SL_MULTIPLIER, atr_val, r_qty)
            sl = entry - d
            tp = entry + cfg.ATR_LONG_TP_MULTIPLIER * atr_val
            if cur <= sl:
                sl = cur - d   # only the STOP is re-based; TP stays entry-based (never on the losing side)
        else:
            d = _sl_distance(cfg.ATR_SHORT_SL_MULTIPLIER, atr_val, r_qty)
            sl = entry + d
            tp = entry - cfg.ATR_SHORT_TP_MULTIPLIER * atr_val
            if cur >= sl:
                sl = cur + d
        pos = dict(existing or {})
        pos.update({
            'side': side, 'symbol': symbol,
            'qty_eth': pos.get('qty_eth') or ((watchlist_position_usd() / entry) if entry else 0.0),
            'entry_price': pos.get('entry_price') or entry,
            'entry_time': pos.get('entry_time') or entry_time,
            'signal_time': pos.get('signal_time') or sig_time,
            'atr': atr_val, 'sl': sl, 'tp': tp,
            'trail_active': bool(pos.get('trail_active')) and pos.get('trail_stop') is not None,
            'trail_stop': pos.get('trail_stop') if pos.get('trail_active') else None,
            'highest_high': max(float(pos.get('highest_high') or entry), cur, entry),
            'lowest_low': min(float(pos.get('lowest_low') or entry), cur, entry),
            'entry_fee': pos.get('entry_fee') or 0.0,
            'source': pos.get('source') or 'restored_live',
        })
        state.setdefault('positions', {})[symbol] = pos
        wl = state.setdefault('watchlist', {})
        if symbol not in wl:
            wl[symbol] = {'market': 'crypto', 'added_at': now.isoformat(), 'added_signal': side, 'restored_for_live': True}
        save_state(state)
        print(f'LIVE RESTORE | {side} {symbol} | entry={entry:.6f} | ATR={atr_val:.6f} | SL={sl:.6f} | TP={tp:.6f} | '
              f'{len(same)} üyenin canlı pozisyonu için SL/TP yeniden kuruldu', flush=True)


def run_watchlist_symbol(state, symbol, now):
    """Fetch data, refresh the signal snapshot, and manage a paper position for
    one manually-added crypto watchlist symbol using the exact same strategy
    and indicators as the main ETH engine (USD-M Binance Futures klines)."""
    df = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
    daily_df = fetch_cached(symbol, 'USD_M', '1d', 400)
    daily_closed = daily_df.iloc[:-1].copy()
    volatile_now, atrp_pct, _ = is_volatile_daily(
        daily_closed, cfg.VOLATILITY_ATR_LENGTH, cfg.VOLATILITY_PERCENTILE_LENGTH,
        cfg.VOLATILITY_LOW_PERCENTILE, cfg.VOLATILITY_HIGH_PERCENTILE,
    )
    closed = df.iloc[:-1].copy()
    enriched = add_indicators(closed, cfg)
    latest = enriched.iloc[-1]
    latest_closed_time = latest['close_time']
    i = len(enriched) - 1
    go_long, go_short = crypto_signals(enriched, i)
    blocked = cfg.USE_VOLATILE_FILTER and volatile_now

    def _fmt(v):
        try:
            return round(float(v), 4)
        except Exception:
            return None

    final_signal = 'VOLATILE_BLOCK' if blocked else ('LONG' if go_long else ('SHORT' if go_short else 'NONE'))
    state.setdefault('watchlist_signals', {})[symbol] = {
        'price': float(df.iloc[-1]['close']),
        'final': final_signal,
        'atrp_percentile_1d': atrp_pct,
        'updated_at': now.isoformat(),
        # Same shape as the main ETH engine's state['signals'], so the dashboard
        # can show an identical detail card for any watchlist crypto symbol.
        'indicators': {
            'ema': 'BULLISH' if float(latest.get('ema_fast', 0)) > float(latest.get('ema_slow', 0)) else 'BEARISH',
            'supertrend': 'BULLISH' if bool(latest.get('supertrend_direction', False)) else 'BEARISH',
            'adx': _fmt(latest.get('adx')), 'rsi': _fmt(latest.get('rsi')),
            'cci': _fmt(latest.get('cci')), 'stoch': 'K/D loaded',
            'macd': 'BULLISH' if float(latest.get('macd', 0)) > float(latest.get('macd_signal', 0)) and float(latest.get('macd_hist', 0)) > 0 else 'BEARISH',
            'volatility': 'BLOCKED' if blocked else 'OK',
            'atrp_percentile_1d': _fmt(atrp_pct),
            'final': final_signal,
        },
    }

    # Manage an existing paper position first, on the live (still-forming) candle.
    if symbol in state.get('positions', {}):
        process_intrabar_symbol(state, symbol, df.iloc[-1], now, live_eligible=True)
    if symbol in state.get('positions', {}):
        try:
            check_early_exit(state, symbol, float(df.iloc[-1]['close']), now)
        except Exception as e:
            print(f'EARLY EXIT | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
    if symbol in state.get('positions', {}):
        try:
            check_m15_reversal_exit(state, symbol, now)
        except Exception as e:
            print(f'M15 EXIT | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
    if symbol in state.get('positions', {}):
        try:
            check_trend_stop(state, symbol, closed, now, float(df.iloc[-1]['close']))
        except Exception as e:
            print(f'TREND SL | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
    if symbol not in state.get('watchlist', {}):
        save_state(state)
        return                              # removed after a stop-out: nothing more to do for it

    waits = state.setdefault('entry_wait', {})
    if symbol in state.get('positions', {}):
        waits.pop(symbol, None)
    elif symbol in waits:
        try:
            process_entry_wait(state, symbol, waits[symbol], closed, latest, df, go_long, go_short, blocked, now)
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                raise
            print(f'ENTRY WAIT | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
        save_state(state)
        return

    last_map = state.setdefault('symbol_last_closed', {})
    last_ts = pd.Timestamp(last_map.get(symbol)) if last_map.get(symbol) else None
    is_new_candle = last_ts is None or latest_closed_time > last_ts
    blocked_map = state.setdefault('entry_blocked', {})
    pend = blocked_map.get(symbol)
    # A signal that was refused by an entry guard is re-tried every cycle for
    # the rest of that candle (guards can lift: BTC lock released, a slot frees
    # up, price comes back), instead of waiting for the next 4H close.
    is_retry = (not is_new_candle) and bool(pend) and pend.get('candle') == latest_closed_time.isoformat()
    if is_new_candle or is_retry:
        last_map[symbol] = latest_closed_time.isoformat()
        if symbol in state.get('positions', {}):
            blocked_map.pop(symbol, None)
        else:
            if blocked:
                go_long = go_short = False
            sig_close = float(latest['close']); sig_atr = float(latest['atr']); cur_px = float(df.iloc[-1]['close'])
            side_wanted = 'LONG' if (go_long and not go_short) else ('SHORT' if (go_short and not go_long) else None)
            if side_wanted is None:
                blocked_map.pop(symbol, None)
            elif ENTRY_WAIT_MODE != 'off' and ((last_ts is None and is_new_candle) or (
                    ENTRY_WAIT_MODE == 'on' and PULLBACK_MODE == 'on' and side_wanted == 'LONG' and is_new_candle
                    and bool(((state.get('watchlist') or {}).get(symbol) or {}).get('auto_added')))):
                # Just added from the scanner: the signal may be hours old.
                if ENTRY_WAIT_MODE == 'on':
                    waits[symbol] = {'side': side_wanted, 'since': now.isoformat(), 'candle': latest_closed_time.isoformat()}
                    print(f'ENTRY WAIT | {side_wanted} {symbol} | eklendi, 15dk/1s/4s mumları uyumlu olunca pozisyon açılacak', flush=True)
                    try:
                        process_entry_wait(state, symbol, waits[symbol], closed, latest, df, go_long, go_short, blocked, now)
                    except Exception as e:
                        if type(e).__name__ == 'BinanceCooldown':
                            raise
                        print(f'ENTRY WAIT | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
                    save_state(state)
                    return
                try:
                    tf, streak = _entry_wait_eval(symbol, side_wanted, closed, now)
                    print(f'ENTRY WAIT (log modu, engellenmedi) | {side_wanted} {symbol} | 15dk={tf["15m"]} 1s={tf["1h"]} 4s={tf["4h"]} ters 1s mum={streak}', flush=True)
                except Exception as e:
                    print(f'ENTRY WAIT | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
                allowed, why = entry_guard_check(state, symbol, side_wanted, now, sig_close, sig_atr, cur_px, quiet=is_retry)
                if allowed:
                    allowed, why = quality_gate(state, symbol, side_wanted, latest, df, now, quiet=is_retry)
                if allowed:
                    px = exec_price(cur_px, 'BUY' if side_wanted == 'LONG' else 'SELL')
                    blocked_map.pop(symbol, None)
                    enter_symbol(state, symbol, side_wanted, px, latest, now, live_eligible=True)
            else:
                allowed, why = entry_guard_check(state, symbol, side_wanted, now, sig_close, sig_atr, cur_px, quiet=is_retry)
                if allowed:
                    allowed, why = quality_gate(state, symbol, side_wanted, latest, df, now, quiet=is_retry)
                if allowed:
                    # Fill at the CURRENT price (the moment of entry), not the forming 4H
                    # candle's open, which can be hours old when a coin is added mid-candle.
                    px = exec_price(cur_px, 'BUY' if side_wanted == 'LONG' else 'SELL')
                    blocked_map.pop(symbol, None)
                    enter_symbol(state, symbol, side_wanted, px, latest, now, live_eligible=True)
                else:
                    rec = {'candle': latest_closed_time.isoformat(), 'side': side_wanted,
                           'codes': list(LAST_BLOCK_CODES), 'reason': why, 'at': now.isoformat()}
                    if is_new_candle:
                        print(f"ENTRY RETRY | {symbol} | {side_wanted} engelli, aynı mum içinde her turda yeniden denenecek", flush=True)
                    blocked_map[symbol] = rec
    save_state(state)


def run_us_stock_watchlist_symbol(state, symbol, now):
    """Manage a paper position for one manually-added US stock (S&P 500 /
    Nasdaq-100) watchlist symbol, using the exact same strategy/indicators as
    the main ETH engine, sourced from TradingView (NASDAQ/NYSE/AMEX
    auto-detected per symbol) instead of Binance klines.

    US equities trade in sessions, not 24/7, so a 4H bar only counts once it
    has actually closed in America/New_York time — same closed-candle
    handling us_scanner.py uses for the standalone scanner tab.

    Execution-model note (paper only): unlike the crypto engine, which fills
    on the *next* candle's open (always minutes away on a 24/7 market), this
    fills at the signal bar's own close. Waiting for "the next bar's open" on
    an equity can mean waiting through a weekend/holiday gap, so filling at
    the just-closed bar's close is the simpler, still-conservative choice for
    a simulation. This is disclosed to the user, not hidden."""
    from us_scanner import _resolve_tv_bars

    raw_df, _exchange = _resolve_tv_bars(symbol, "240", 300)
    df = add_close_time(raw_df, hours=4)
    now_ny = pd.Timestamp.now(tz='America/New_York')
    closed = df[df['close_time'].dt.tz_convert('America/New_York') <= now_ny].copy()
    if len(closed) < 60:
        return  # not enough closed history yet to compute indicators safely

    daily_raw, _ = _resolve_tv_bars(symbol, "1D", 400)
    daily_local_date = daily_raw['timestamp'].dt.tz_convert('America/New_York').dt.date
    daily_closed = daily_raw.loc[daily_local_date < now_ny.date()].copy()
    volatile_now, atrp_pct, _ = is_volatile_daily(
        daily_closed, cfg.VOLATILITY_ATR_LENGTH, cfg.VOLATILITY_PERCENTILE_LENGTH,
        cfg.VOLATILITY_LOW_PERCENTILE, cfg.VOLATILITY_HIGH_PERCENTILE,
    )

    enriched = add_indicators(closed, cfg)
    latest = enriched.iloc[-1]
    latest_closed_time = latest['close_time']
    i = len(enriched) - 1
    go_long = long_signal(enriched, i, cfg)
    go_short = short_signal(enriched, i, cfg)
    blocked = cfg.USE_VOLATILE_FILTER and volatile_now

    def _fmt(v):
        try:
            return round(float(v), 4)
        except Exception:
            return None

    final_signal = 'VOLATILE_BLOCK' if blocked else ('LONG' if go_long else ('SHORT' if go_short else 'NONE'))
    state.setdefault('watchlist_signals', {})[symbol] = {
        'price': float(closed.iloc[-1]['close']),
        'final': final_signal,
        'atrp_percentile_1d': atrp_pct,
        'updated_at': now.isoformat(),
        'indicators': {
            'ema': 'BULLISH' if float(latest.get('ema_fast', 0)) > float(latest.get('ema_slow', 0)) else 'BEARISH',
            'supertrend': 'BULLISH' if bool(latest.get('supertrend_direction', False)) else 'BEARISH',
            'adx': _fmt(latest.get('adx')), 'rsi': _fmt(latest.get('rsi')),
            'cci': _fmt(latest.get('cci')), 'stoch': 'K/D loaded',
            'macd': 'BULLISH' if float(latest.get('macd', 0)) > float(latest.get('macd_signal', 0)) and float(latest.get('macd_hist', 0)) > 0 else 'BEARISH',
            'volatility': 'BLOCKED' if blocked else 'OK',
            'atrp_percentile_1d': _fmt(atrp_pct),
            'final': final_signal,
        },
    }

    # Manage an existing paper position first, using the most recent known price.
    if symbol in state.get('positions', {}):
        process_intrabar_symbol(state, symbol, closed.iloc[-1], now)

    last_map = state.setdefault('symbol_last_closed', {})
    last_ts = pd.Timestamp(last_map.get(symbol)) if last_map.get(symbol) else None
    if last_ts is None or latest_closed_time > last_ts:
        last_map[symbol] = latest_closed_time.isoformat()
        if symbol not in state.get('positions', {}):
            if blocked:
                go_long = go_short = False
            if go_long and not go_short:
                px = exec_price(float(closed.iloc[-1]['close']), 'BUY')
                enter_symbol(state, symbol, 'LONG', px, latest, now)
            elif go_short and not go_long:
                px = exec_price(float(closed.iloc[-1]['close']), 'SELL')
                enter_symbol(state, symbol, 'SHORT', px, latest, now)
    save_state(state)


def sync_bist_watchlist_signals(state, now):
    """BIST symbols are observation-only (no paper trading, per bist_scanner's
    design) — just mirror the latest cached scan result for any watched symbol
    so the dashboard can show a live signal without extra TradingView calls."""
    try:
        from bist_scanner import snapshot as bist_snapshot
        results = {r.get('symbol'): r for r in bist_snapshot().get('results', [])}
    except Exception:
        return
    changed = False
    for symbol, w in state.get('watchlist', {}).items():
        if w.get('market') != 'bist':
            continue
        r = results.get(symbol)
        if not r:
            continue
        state.setdefault('watchlist_signals', {})[symbol] = {
            'price': r.get('price'), 'final': r.get('signal'),
            'atrp_percentile_1d': r.get('atrp_percentile_1d'), 'updated_at': now.isoformat(),
            # BIST scanner doesn't compute EMA/volatility-veto fields, so those two
            # keys are simply absent here; the dashboard shows '—' for them.
            'indicators': {
                'supertrend': 'BULLISH' if r.get('st') == 'BULL' else ('BEARISH' if r.get('st') == 'BEAR' else None),
                'adx': r.get('adx'), 'rsi': r.get('rsi'), 'cci': r.get('cci'),
                'stoch': f"{r.get('stoch_k','—')} / {r.get('stoch_d','—')}",
                'macd': 'BULLISH' if r.get('macd') == 'BULL' else ('BEARISH' if r.get('macd') == 'BEAR' else None),
                'atrp_percentile_1d': r.get('atrp_percentile_1d'),
                'final': r.get('signal'),
            },
        }
        changed = True
    if changed:
        save_state(state)


# =============================================================================
# SUPERTREND MOTORU (1 saatlik mum, saat basi tarama, 5 mum onay) - tek giris/cikis sistemi
#   Giris : scanner_st'in saat basi taramasindaki LONG/SHORT sinyali (supertrend_signal.py)
#   Cikis : basamakli kar kilidi (ST_LOCK_TIERS, sabit TP yok) |
#           Supertrend stop'u (dinamik: LONG yesil cizginin altinda, SHORT kirmizi cizginin ustunde mum kapanisi) |
#           felaket freni (girisen ST_EMERGENCY_STOP_PCT % ters hareket; 0 = kapali)
#   ATR stop/trailing, breakeven, time stop, profit lock, zarar freni, trend-SL, 15dk reversal (eski, kapali)
#   cikisi ve 8-puan stratejisi bu yolda KULLANILMAZ.
# =============================================================================
ST_MAX_OPEN = int(_env_float('ST_MAX_OPEN_POSITIONS', 10))
ST_SCAN_MAX_AGE_H = _env_float('ST_SCAN_MAX_AGE_H', 0.75)     # bundan eski tarama sonucu ile islem acilmaz (restart sonrasi)
_ST_REASON = {'UT_EXIT': 'ST_UT_EXIT', 'TP': 'ST_TP', 'TRAIL_LOCK': 'ST_TRAIL_LOCK', 'ST_STOP': 'ST_STOP', 'EMERGENCY_STOP': 'EMERGENCY_STOP',
              'REGIME_PROFIT': 'ST_REGIME_PROFIT', 'REGIME_CUT': 'ST_REGIME_CUT'}


def _fmt_px(x):
    x = float(x)
    return f'{x:,.2f}' if x >= 100 else f'{x:.4f}' if x >= 1 else f'{x:.5f}' if x >= 0.01 else f'{x:.7f}'


def _tr_time(iso):
    try:
        from zoneinfo import ZoneInfo
        return pd.Timestamp(iso).tz_convert(ZoneInfo('Europe/Istanbul')).strftime('%d.%m.%Y %H:%M')
    except Exception:
        return str(iso)[:16]


def _usdt(x):
    return f'{float(x):,.2f} USDT'


_EXIT_NOTES = {}     # sembol -> kapanis mesajina eklenecek ayrinti satiri
_ST_REASON_TR = {'ST_UT_EXIT': 'UT Bot ters yönde sinyal verdi', 'ST_STOP': 'Supertrend stop (mum çizgiyi ters yönde kapattı)', 'ST_TP': 'Kâr al (TP)',
                 'ST_TRAIL_LOCK': 'Kâr kilidi', 'EMERGENCY_STOP': 'Acil stop',
                 'ST_REGIME_PROFIT': 'BTC trendi döndü: kâr alındı', 'ST_REGIME_CUT': 'BTC trendi döndü: ters yön sınırı (en çok zarardaki kapatıldı)'}


TG_DISCLAIMER = "\n\n⚠️ Yasal Uyarı: Bu mesaj yatırım tavsiyesi değildir; trend algoritmasının teknik gösterge çıktısıdır. LONG/SHORT bilgisi yalnızca bilgi amaçlıdır, fiyat yönünü veya kazancı garanti etmez. İşlemler yüksek risk içerir; kendi risk analizinizi yapın."


def st_entry_message(pos):
    side = pos['side']
    kind = {'LONG': 'Supertrend yukarı kırıldı', 'SHORT': 'Supertrend aşağı kırıldı',
            'RE_LONG': 'Stop sonrası yeniden LONG', 'RE_SHORT': 'Stop sonrası yeniden SHORT',
            'UT_LONG': 'UT Bot BUY (ikinci şans)', 'UT_SHORT': 'UT Bot SELL (ikinci şans)',
            'CONF_LONG': 'Supertrend kırılımı + UT Bot BUY', 'CONF_SHORT': 'Supertrend kırılımı + UT Bot SELL',
            'MANUAL_LONG': 'MANUEL açılış (Supertrend yönünde)', 'MANUAL_SHORT': 'MANUEL açılış (Supertrend yönünde)'}.get(pos.get('st_kind'), 'Supertrend sinyali')
    base = pos['symbol'].replace('USDT', '')
    notional = pos['entry_price'] * pos['qty_eth']
    return (f"{'🟢' if side == 'LONG' else '🔴'} HEROBOT-AI — YENİ POZİSYON{' (MANUEL)' if pos.get('manual') else ''}\n\n"
            f"{side} {pos['symbol']}\n"
            f"İşlem tutarı: {_usdt(notional)}\n"
            f"Adet: {pos['qty_eth']:.4f} {base}\n"
            f"Giriş: {_fmt_px(pos['entry_price'])} USDT\n"
            f"Stop (Supertrend çizgisi, mum kapanışında; çizgiyle birlikte hareket eder): {_fmt_px(pos['st_level']) + ' USDT' if pos.get('st_level') else '-'}\n"
            + (f"TP (%{sts.TP_PCT:g}): {_fmt_px(pos['tp'])} USDT\n" if sts.TP_PCT > 0 else f"Sabit TP yok · ilk kilit hedefi: {_fmt_px(pos['tp'])} USDT\n")
            + "Kâr kilidi: kademeli (aktif)\n"
            + (f"Acil stop (%{sts.EMERGENCY_STOP_PCT:g}): {_fmt_px(pos['emergency_stop'])} USDT\n" if pos.get('emergency_stop') else "")
            +
            f"Sinyal: {kind} · {_tr_time(pos['signal_time'])} (TR)" + TG_DISCLAIMER)


def st_exit_message(trade, manual=False):
    side = trade['side']
    base = trade['symbol'].replace('USDT', '')
    qty = float(trade['qty_eth'])
    notional = float(trade['entry_price']) * qty
    net = float(trade['net_pnl'])
    pct = (net / notional * 100.0) if notional else 0.0
    try:
        mins = int((pd.Timestamp(trade['exit_time']) - pd.Timestamp(trade['entry_time'])).total_seconds() // 60)
        dur = f'{mins // 60}s {mins % 60}dk' if mins >= 60 else f'{mins}dk'
    except Exception:
        dur = '-'
    sign = '+' if net >= 0 else '-'
    return (f"{'✅' if net >= 0 else '🛑'} HEROBOT-AI — POZİSYON KAPANDI{' (MANUEL)' if manual else ''}\n\n"
            f"{side} {trade['symbol']}\n"
            f"İşlem tutarı: {_usdt(notional)} · Adet: {qty:.4f} {base}\n"
            f"Giriş: {_fmt_px(trade['entry_price'])} → Çıkış: {_fmt_px(trade['exit_price'])} USDT\n"
            f"Net K/Z: {sign}{abs(net):,.2f} USDT ({sign}{abs(pct):.2f}%)\n"
            f"Ücretler: {float(trade['fees']):,.2f} USDT\n"
            f"Çıkış nedeni: {_ST_REASON_TR.get(trade['reason'], trade['reason'])}\n"
            f"Süre: {dur}\n"
            + (f"Ayrıntı: {_EXIT_NOTES.pop(trade['symbol'], '')}\n" if _EXIT_NOTES.get(trade['symbol']) else "")
            + f"Bakiye: {_usdt(trade['equity_after'])}" + TG_DISCLAIMER)


def _st_is_crypto_pos(state, symbol):
    return ((state.get('watchlist') or {}).get(symbol) or {}).get('market') == 'crypto'


def _st_open_notional(state):
    return sum(float(p.get('qty_eth') or 0) * float(p.get('entry_price') or 0) for p in (state.get('positions') or {}).values())


_REGIME_WARN = {'t': 0.0}


def st_extra_gate(state, symbol, sig, price, relax=False):
    """Ek giris kapilari: yeni listeleme | BTC rejimi (trend aleyhine en fazla N pozisyon) | boyut/maruziyet siniri."""
    side = sig['side']
    try:
        if scanner_st15.is_new_listing(symbol):
            return False, f'NEW_LISTING(<{scanner_st15.MIN_LISTING_DAYS:g}g)'
    except Exception:
        pass
    if ST_MIN_PRICE_USD > 0 and price and float(price) < ST_MIN_PRICE_USD:
        return False, f'LOW_PRICE(fiyat {float(price):.6g} < {ST_MIN_PRICE_USD:g} USD)'
    if ST_MAX_TICK_PCT > 0 and price:             # fiyat adimi / fiyat: cok iri tick = kotu stop/giris dolumu
        try:
            _f = scanner_st15.blive._symbol_filters(symbol) or {}
            _tick = float((_f.get('PRICE_FILTER') or {}).get('tickSize') or 0)
            if _tick > 0:
                _tp = _tick / float(price) * 100.0
                if _tp > ST_MAX_TICK_PCT:
                    return False, f'COARSE_TICK(tick %{_tp:.3f} > %{ST_MAX_TICK_PCT:g})'
        except Exception as e:
            print(f'ST GATE | {symbol} tick bilgisi okunamadi ({type(e).__name__}); kural atlandi', flush=True)
    if ST_MIN_VOL_USD > 0:                        # 24s USDT hacmi (son 96 kapanmis 15dk mum) bu degerin altindaysa giris yok
        try:
            _d24 = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
            _v24 = float(_d24.iloc[:-1].tail(96)['quote_volume'].sum())
            if _v24 < ST_MIN_VOL_USD:
                return False, f'LOW_24H_VOLUME(24s hacim {_v24 / 1e6:.0f}M < {ST_MIN_VOL_USD / 1e6:.0f}M USDT)'
        except Exception as e:
            print(f'ST GATE | {symbol} 24s hacim okunamadi ({type(e).__name__}); kural atlandi', flush=True)
    if sts.MIN_REL_VOL > 0 and sig.get('signal_time') is not None and not relax:
        try:
            _dv = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
            _rv = sts.signal_rel_volume(_dv.iloc[:-1].copy().set_index('close_time'), sig['signal_time'])
            if _rv is not None and _rv < sts.MIN_REL_VOL:
                return False, f'LOW_VOLUME(goreli hacim {_rv:.2f} < {sts.MIN_REL_VOL:g})'
        except Exception as e:
            print(f'ST GATE | {symbol} hacim filtresi okunamadi ({type(e).__name__}); kural atlandi', flush=True)
    if sts.COUNTER_TREND_MAX >= 0 and symbol != sts.REGIME_SYMBOL and not relax:
        reg = None
        try:
            _d = fetch_cached(sts.REGIME_SYMBOL, 'USD_M', BTC_REGIME_INTERVAL, 300)
            reg = sts.regime_direction(_d.iloc[:-1])
        except Exception as e:
            if time.time() - _REGIME_WARN['t'] > 600:
                _REGIME_WARN['t'] = time.time()
                print(f'ST GATE | {sts.REGIME_SYMBOL} rejimi okunamadi ({type(e).__name__}); kural atlandi', flush=True)
        if reg and side != reg:
            n_counter = sum(1 for p in (state.get('positions') or {}).values() if p.get('side') != reg)
            if n_counter >= sts.COUNTER_TREND_MAX:
                return False, f'COUNTER_TREND_LIMIT({sts.REGIME_SYMBOL} {reg}, aleyhte {n_counter}/{sts.COUNTER_TREND_MAX})'
    lvl = sig.get('st') if sig.get('st') is not None else sig.get('level')
    n, why = st_notional(state, _st_open_notional(state), price, lvl)
    if n <= 0:
        return False, why or 'SIZE'
    return True, 'OK'


def st_open_position(state, symbol, sig, price_raw, atr_val, now, manual=False):
    side = sig['side']
    sign = 1.0 if side == 'LONG' else -1.0
    px = exec_price(price_raw, 'BUY' if side == 'LONG' else 'SELL')
    qty = (watchlist_position_usd() / px) if px else 0.0
    level = float(sig['level']) if sig.get('level') is not None else None
    if sts.ST_STOP_MODE == 'flip' and sig.get('st') is not None:
        level = float(sig['st'])          # stop = yeni olusan Supertrend cizgisi (her turda guncellenir)
    _notional, _why = st_notional(state, _st_open_notional(state), px, level)
    if _notional <= 0:
        print(f'ST ENTRY | {symbol} atlandi: pozisyon boyutu/maruziyet siniri ({_why})', flush=True)
        return
    qty = _notional / px if px else 0.0
    pos = {
        'side': side, 'symbol': symbol, 'qty_eth': qty,
        'entry_price': px, 'entry_time': now.isoformat(),
        'signal_time': pd.Timestamp(sig['signal_time']).isoformat(), 'atr': float(atr_val or 0.0),
        'sl': level if level is not None else px * (1 - sign * 0.06),
        'tp': px * (1 + sign * (sts.TP_PCT if sts.TP_PCT > 0 else sts.next_lock_target(0.0)) / 100.0),   # TP kapaliysa: ilk kilit hedefi
        'trail_active': False, 'trail_stop': None, 'highest_high': px, 'lowest_low': px,
        'entry_fee': fee(px * qty), 'source': 'st',
        'st_level': level, 'st_kind': sig.get('kind'), 'peak_pct': 0.0,
        'st_intrabar': bool(sig.get('intrabar')), 'st_confirmed': not sig.get('intrabar'),
        'emergency_stop': (px * (1 - sign * sts.EMERGENCY_STOP_PCT / 100.0)) if sts.EMERGENCY_STOP_PCT > 0 else None,
    }
    if manual:
        pos['manual'] = True                                   # elle acilan pozisyon: stop/kilit/acil stop ayni kurallarla yonetilir, canli hesaplara YANSIMAZ
    state.setdefault('positions', {})[symbol] = pos
    state.setdefault('watchlist', {})[symbol] = {
        'symbol': symbol, 'market': 'crypto', 'added_at': now.isoformat(), 'added_signal': side,
        'note': 'Manuel' if manual else f'Supertrend {iv_label(CRYPTO_INTERVAL)}', 'st_auto': not manual, 'st_manual': bool(manual)}
    state['equity'] -= pos['entry_fee']
    state.setdefault('watchlist_signals', {})[symbol] = {'price': px, 'final': side, 'updated_at': now.isoformat()}
    (state.get('st_rewatch') or {}).pop(symbol, None)
    if manual:
        pass                                                                             # elle acilista tuketilecek sinyal yok
    elif sig.get('conf'):                                                                  # birlesik giris: hem Supertrend donusu hem UT sinyali tuketilir
        state.setdefault('st_traded', {})[symbol] = pd.Timestamp(sig['st_time']).isoformat()
        state.setdefault('ut_traded', {})[symbol] = pd.Timestamp(sig['ut_time']).isoformat()
    else:
        state.setdefault('ut_traded' if sig.get('ut') else 'st_traded', {})[symbol] = pos['signal_time']      # UT ikinci sans girisi Supertrend sinyalinin kaydini ezmez
    save_state(state)
    send_message(st_entry_message(pos))
    print(f"ST {'MANUEL ACILIS' if manual else 'ENTRY'} | {side} {symbol} | {sig.get('kind')}{' (mum-ici)' if sig.get('intrabar') else ''} | price={px:.6f} | seviye={level} | TP={pos['tp']:.6f} | "
          f"acil stop={('%.6f' % pos['emergency_stop']) if pos.get('emergency_stop') else 'kapali'}", flush=True)
    if manual:
        return pos
    try:
        live_trading.on_entry_signal(symbol, side, px, source='watchlist', stop_level=level,
                                     guard_ctx=live_guard_ctx(state, {'close': sig['signal_close'], 'atr': atr_val}, px))
    except Exception as e:
        print(f'LIVE | ERROR | {type(e).__name__}: {e}', flush=True)


def st_scan_and_trade(state, now):
    """Saat basi taramasi bittiyse sinyalleri isler (her tarama sonucu yalnizca BIR kez)."""
    snap = scanner_st15.snapshot()
    done = snap.get('finished_at')
    if snap.get('status') != 'READY' or not done or state.get('st_last_scan_done') == done:
        return
    state['st_last_scan_done'] = done
    asof = pd.Timestamp(snap['asof'])
    if asof != asof.floor(f'{SCAN_EVERY_MIN}min'):
        save_state(state)
        return                                    # manuel (saat basi olmayan) tarama islem acmaz
    if (now - pd.Timestamp(done)).total_seconds() / 3600.0 > ST_SCAN_MAX_AGE_H:
        print('ST SCAN | sonuc cok eski, islem acilmadi', flush=True)
        save_state(state)
        return
    rows = [r for r in snap.get('results', []) if (r.get('signal') in ('LONG', 'SHORT') and r.get('entry')) or r.get('ut_side') or r.get('conf_side')]     # Supertrend kirilimi (son 10 mum) VEYA UT Bot ikinci sans sinyali
    rows.sort(key=lambda r: -(r.get('volume') or 0))
    print(f"ST SCAN | {sum(1 for r in rows if r.get('entry'))} supertrend sinyali, {sum(1 for r in rows if r.get('ut_side'))} UT Bot sinyali, {sum(1 for r in rows if r.get('conf_side'))} birlesik (ST+UT) | asof={asof.isoformat()}", flush=True)
    for r in rows:
        symbol = r['symbol']
        try:
            if symbol in (state.get('positions') or {}):
                continue
            attempts = []
            if r.get('conf_side') and r.get('conf_time'):                  # Supertrend + UT Bot ayni yonde: once bu denenir
                attempts.append(('CONF', {'side': r['conf_side'], 'kind': 'CONF_' + r['conf_side'], 'signal_time': r['conf_time'],
                                          'signal_close': r['conf_close'], 'level': r.get('conf_level'), 'st': r.get('conf_st'),
                                          'age_bars': r.get('conf_age'), 'conf': True,
                                          'st_time': r.get('conf_st_time'), 'ut_time': r.get('conf_ut_time')}))
            if r.get('signal') in ('LONG', 'SHORT') and r.get('entry') and r.get('signal_time'):
                attempts.append(('ST', {'side': r['signal'], 'kind': r.get('signal_kind'), 'signal_time': r['signal_time'],
                                        'signal_close': r['signal_close'], 'level': r.get('level'), 'st': r.get('signal_st'), 'age_bars': r.get('signal_age')}))
            if r.get('ut_side') and r.get('ut_time'):
                attempts.append(('UT', {'side': r['ut_side'], 'kind': 'UT_' + r['ut_side'], 'signal_time': r['ut_time'],
                                        'signal_close': r['ut_close'], 'level': None, 'st': r.get('ut_st') or r.get('st'),
                                        'age_bars': r.get('ut_age'), 'ut': True, 'ext_level': r.get('ut_ext_level')}))
            df = None
            for src, sig in attempts:
                if src == 'CONF':
                    if state.get('st_traded', {}).get(symbol) == sig.get('st_time') or state.get('ut_traded', {}).get(symbol) == sig.get('ut_time'):
                        continue                  # bu Supertrend donusu / UT sinyaliyle zaten islem acildi
                elif state.get('ut_traded' if src == 'UT' else 'st_traded', {}).get(symbol) == sig['signal_time']:
                    continue                      # bu sinyalle zaten islem acildi
                if len(state.get('positions') or {}) >= ST_MAX_OPEN:
                    print(f'ST ENTRY | {symbol} atlandi: acik pozisyon siniri ({ST_MAX_OPEN})', flush=True)
                    raise StopIteration
                if df is None:
                    df = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
                    price = float(df.iloc[-1]['close'])
                    ind = df.iloc[:-1].copy().set_index('close_time')
                ok, why = sts.entry_allowed(sig, price, ind, symbol=symbol)
                if ok:
                    ok, why = st_extra_gate(state, symbol, sig, price)
                if not ok:
                    print(f"{'UT ENTRY' if src == 'UT' else ('CONF ENTRY' if src == 'CONF' else 'ST ENTRY')} | {sig['side']} {symbol} atlandi: {why}", flush=True)
                    log_rejected(state, symbol, src, sig, price, why, r.get('volume'))
                    continue                      # Supertrend girisi reddedildiyse sirada UT Bot ikinci sansi var
                st_open_position(state, symbol, sig, price, r.get('atr'), now)
                break
        except StopIteration:
            break
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                print('ST SCAN | Binance bekleme suresi aktif, kalan sinyaller atlandi', flush=True)
                break
            print(f'ST ENTRY | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
    st_manual_watch_scan(state, now, skip_symbols={r['symbol'] for r in rows})
    save_state(state)


_PX_CACHE = {'t': 0.0, 'd': {}}
_IB_SKIP = {}


def _all_prices():
    """Tum USDT-M sembollerin canli fiyati (tek istek, 15 sn onbellek)."""
    if time.time() - _PX_CACHE['t'] < 15.0 and _PX_CACHE['d']:
        return _PX_CACHE['d']
    data = scanner_st15._get(f"{scanner_st15.FAPI}/fapi/v1/ticker/price", {})
    d = {x['symbol']: float(x['price']) for x in data if x.get('symbol') and x.get('price')}
    _PX_CACHE['d'] = d; _PX_CACHE['t'] = time.time()
    return d


def st_intrabar_short_check(state, now):
    """MUM-ICI SHORT: son saat-basi taramada trendi YUKARI olan coinlerde, canli fiyat yesil cizginin altina inerse
    mum kapanisini beklemeden SHORT acar (ayni giris kapilari: hacim, BTC rejimi, boyut/maruziyet, stop mesafesi).
    SL: kirmizi cizginin hemen ustu, mum KAPANISINDA calisir (check_exit)."""
    if not sts.SHORT_INTRABAR:
        return
    snap = scanner_st15.snapshot()
    if snap.get('status') != 'READY' or not snap.get('asof'):
        return
    if pd.Timestamp(snap['asof']) != pd.Timestamp(now).floor(f'{SCAN_EVERY_MIN}min'):
        return                                            # tarama bu saatin mumuna ait degil: cizgiler guncel degil
    if len(state.get('positions') or {}) >= ST_MAX_OPEN:
        return
    rows = [r for r in snap.get('results', []) if r.get('trend') == 'UP' and r.get('st') and r['symbol'] not in (state.get('positions') or {})]
    if not rows:
        return
    px = _all_prices()
    trig = [r for r in rows if px.get(r['symbol']) and px[r['symbol']] < float(r['st'])]
    trig.sort(key=lambda r: -(r.get('volume') or 0))
    for r in trig:
        symbol = r['symbol']
        try:
            if symbol in (state.get('positions') or {}):
                continue
            if time.time() - _IB_SKIP.get(symbol, 0.0) < 300.0:
                continue                                  # yakin zamanda reddedildi: 5 dk sonra tekrar bak
            if len(state.get('positions') or {}) >= ST_MAX_OPEN:
                break
            df = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
            price = float(df.iloc[-1]['close'])
            ind = df.iloc[:-1].copy().set_index('close_time')
            sig = sts.intrabar_short_signal(df, df.iloc[-1]['close_time'])
            if not sig:
                _IB_SKIP[symbol] = time.time()
                continue
            if state.get('st_traded', {}).get(symbol) == pd.Timestamp(sig['signal_time']).isoformat():
                continue                                  # bu mumda zaten islem acildi
            ok, why = sts.entry_allowed(sig, price, ind, symbol=symbol)
            if ok:
                gsig = dict(sig); gsig['signal_time'] = ind.index[-1]       # hacim filtresi: son KAPANMIS mumun goreli hacmi
                ok, why = st_extra_gate(state, symbol, gsig, price)
            if not ok:
                _IB_SKIP[symbol] = time.time()
                print(f"ST ENTRY | SHORT {symbol} (mum-ici) atlandi: {why}", flush=True)
                log_rejected(state, symbol, 'INTRABAR', sig, price, why)
                continue
            st_open_position(state, symbol, sig, price, r.get('atr'), now)
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                print('ST INTRABAR | Binance bekleme suresi aktif, bu tur atlandi', flush=True)
                break
            print(f'ST INTRABAR | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)


def _st_try_open_manual(state, symbol, now, sig=None):
    """Teknik Analiz'den 'Robota Ekle' ile eklenen coin icin, normal giris kurallariyla pozisyon acmayi dener."""
    if symbol in (state.get('positions') or {}):
        return False
    if len(state.get('positions') or {}) >= ST_MAX_OPEN:
        print(f'ST MANUEL | {symbol} atlandi: acik pozisyon siniri ({ST_MAX_OPEN})', flush=True)
        return False
    df = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
    price = float(df.iloc[-1]['close'])
    ind = df.iloc[:-1].copy().set_index('close_time')
    if sig is None:
        sig = sts.latest_entry_signal(ind)
        if sig is None:
            return False
    else:
        # dashboard'dan gelen sinyal eskimis / sonradan bozulmus olabilir: son 3 kapanmis mumda hala gecerli mi?
        fresh = sts.latest_entry_signal(ind)
        if (fresh is None or fresh['side'] != sig.get('side')
                or str(pd.Timestamp(fresh['signal_time']).isoformat()) != str(pd.Timestamp(sig['signal_time']).isoformat())):
            print(f"ST MANUEL | {sig.get('side')} {symbol} atlandi: SIGNAL_STALE (sinyal artik gecerli degil)", flush=True)
            return False
        sig = dict(fresh)
    if state.get('st_traded', {}).get(symbol) == str(pd.Timestamp(sig['signal_time']).isoformat()):
        return False
    ok, why = sts.entry_allowed(sig, price, ind, symbol=symbol)
    if ok:
        ok, why = st_extra_gate(state, symbol, sig, price)
    if not ok:
        print(f"ST MANUEL | {sig.get('side')} {symbol} atlandi: {why}", flush=True)
        return False
    st_open_position(state, symbol, sig, price, None, now)
    return True


def st_open_manual(state, symbol, side, now):
    """Yonetici elle pozisyon acar: sinyal / giris filtresi ARANMAZ. Stop = guncel Supertrend cizgisi, acil stop, kar kilidi (basamak + ATR) ve
    boyut (risk tavani) normal kurallarla otomatik uygulanir. Yon, guncel Supertrend trendiyle ayni olmali (stop cizgisi dogru tarafta kalsin).
    Canli kullanicilara YANSIMAZ. (ok, mesaj) doner."""
    if side not in ('LONG', 'SHORT'):
        return False, 'gecersiz yon'
    if symbol in (state.get('positions') or {}):
        return False, 'bu coinde zaten acik pozisyon var'
    if len(state.get('positions') or {}) >= ST_MAX_OPEN:
        return False, f'acik pozisyon siniri ({ST_MAX_OPEN})'
    df = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
    price = float(df.iloc[-1]['close'])
    ind = df.iloc[:-1].copy().set_index('close_time')
    if len(ind) < 60:
        return False, 'yeterli mum verisi yok'
    st = sts.st_calc(ind, sts.ST_PERIOD, sts.ST_MULT)
    line = float(st['supertrend'].iloc[-1])
    d = int(st['supertrend_direction'].iloc[-1])
    if line != line:
        return False, 'Supertrend cizgisi hesaplanamadi'
    trend = 'LONG' if d == 1 else 'SHORT'
    if trend != side:
        return False, (f"Supertrend su an {'yukari (LONG)' if trend == 'LONG' else 'asagi (SHORT)'} yonunde; {side} icin stop cizgisi fiyatin yanlis tarafinda kalir. "
                       f"Manuel pozisyon yalnizca Supertrend yonunde acilabilir")
    if (side == 'LONG' and price <= line) or (side == 'SHORT' and price >= line):
        return False, 'fiyat Supertrend cizgisinin yanlis tarafinda (cizgi kirilmis olabilir)'
    sig = {'side': side, 'kind': f'MANUAL_{side}', 'level': line, 'st': line, 'signal_time': now, 'signal_close': price,
           'intrabar': False, 'conf': False, 'ut': False}
    before = len(state.get('positions') or {})
    st_open_position(state, symbol, sig, price, None, now, manual=True)
    if len(state.get('positions') or {}) <= before:
        return False, 'pozisyon boyutu/maruziyet siniri nedeniyle acilamadi'
    return True, 'ok'


def st_manual_requests(state, now):
    """Dashboard'dan gelen 'hemen ac' istekleri (Robota Ekle sirasinda gecerli sinyal varsa) ve yoneticinin MANUEL acilis istekleri."""
    mreqs = state.get('st_manual_open') or {}
    if mreqs:
        for symbol, req in list(mreqs.items()):
            try:
                ok, why = st_open_manual(state, symbol, str((req or {}).get('side') or '').upper(), now)
                if not ok:
                    print(f'ST MANUEL ACILIS | {symbol} acilamadi: {why}', flush=True)
                    send_message(f'⚠️ Manuel pozisyon açılamadı: {symbol}\n{why}')
            except Exception as e:
                if type(e).__name__ == 'BinanceCooldown':
                    break
                print(f'ST MANUEL ACILIS | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
            mreqs.pop(symbol, None)
        state['st_manual_open'] = mreqs
        save_state(state)
    reqs = state.get('st_open_req') or {}
    if not reqs:
        return
    for symbol, sig in list(reqs.items()):
        try:
            _st_try_open_manual(state, symbol, now, sig)
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                break
            print(f'ST MANUEL | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
        reqs.pop(symbol, None)
    state['st_open_req'] = reqs
    save_state(state)


def st_manual_watch_scan(state, now, skip_symbols=()):
    """Saat basi taramada: Robota Ekle ile eklenmis (top-500 disinda kalabilen) coinleri de ayni kurallarla degerlendir."""
    for wsym, w in list((state.get('watchlist') or {}).items()):
        if not w.get('st_manual') or w.get('market') != 'crypto' or wsym in skip_symbols:
            continue
        try:
            _st_try_open_manual(state, wsym, now)
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                break
            print(f'ST MANUEL | ERROR | {wsym} | {type(e).__name__}: {e}', flush=True)


def st_regime_flip_check(state, now):
    """BTC Supertrend yonu degistiginde (kapanmis mum): yeni rejime TERS yondeki pozisyonlarda
      1) kari >= ST_REGIME_TAKE_PROFIT_PCT olanlar kapatilir,
      2) kari 0..esik arasinda olanlar basabasa (komisyon payi) cekilir (kilit tabani),
      3) ters yonde hala N'den fazla pozisyon varsa, en cok zarardakilerden baslayarak N'e inene kadar kapatilir.
    Her donus yalnizca BIR kez islenir; rejim okunamazsa atlanir."""
    if not sts.REGIME_FLIP or sts.COUNTER_TREND_MAX < 0:
        return
    # BTC her BTC_REGIME_INTERVAL mum kapanisinda bir kez sorgulanir (30 sn'lik turlarda bos istek atilmaz)
    _bnd = pd.Timestamp(now).floor(_IV_FLOOR.get(BTC_REGIME_INTERVAL, '1h')).isoformat()
    if state.get('btc_regime_bnd') == _bnd:
        return
    try:
        _d = fetch_cached(sts.REGIME_SYMBOL, 'USD_M', BTC_REGIME_INTERVAL, 300)
        reg = sts.regime_direction(_d.iloc[:-1])
    except Exception as e:
        if type(e).__name__ != 'BinanceCooldown' and time.time() - _REGIME_WARN['t'] > 600:
            _REGIME_WARN['t'] = time.time()
            print(f'ST REJIM | {sts.REGIME_SYMBOL} rejimi okunamadi ({type(e).__name__}); donus kontrolu atlandi', flush=True)
        return
    if not reg:
        return
    prev = state.get('btc_regime')
    if prev == reg:
        state['btc_regime_bnd'] = _bnd
        return
    state['btc_regime_bnd'] = _bnd
    state['btc_regime'] = reg
    save_state(state)
    if not prev:
        print(f'ST REJIM | {sts.REGIME_SYMBOL} rejimi: {reg} (ilk okuma)', flush=True)
        return
    counter = {s: p for s, p in (state.get('positions') or {}).items() if _st_is_crypto_pos(state, s) and p.get('side') != reg and s != sts.REGIME_SYMBOL}
    print(f'ST REJIM | {sts.REGIME_SYMBOL} {prev} -> {reg} | ters yonde {len(counter)} pozisyon', flush=True)
    rows = []
    for s, p in counter.items():
        try:
            price = float(fetch_cached(s, 'USD_M', CRYPTO_INTERVAL, 300).iloc[-1]['close'])
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                print('ST REJIM | Binance bekleme suresi aktif; donus islemi bir sonraki turda denenir', flush=True)
                state['btc_regime'] = prev            # bir sonraki turda yeniden dene
                state.pop('btc_regime_bnd', None)
                return
            continue
        sign = 1.0 if p['side'] == 'LONG' else -1.0
        rows.append((s, sign * (price - p['entry_price']) / p['entry_price'] * 100.0, price))
    closed = []

    def _close(s, price, raw):
        p = state['positions'].get(s)
        if not p:
            return
        exit_symbol_position(state, s, price, _ST_REASON[raw], now, live_eligible=not p.get('manual'))
        if ((state.get('watchlist') or {}).get(s) or {}).get('st_auto'):
            for k in ('watchlist', 'watchlist_signals'):
                (state.get(k) or {}).pop(s, None)
        closed.append(s)

    for s, profit, price in rows:
        if profit >= sts.REGIME_TAKE_PROFIT_PCT:
            _close(s, price, 'REGIME_PROFIT')
        elif profit > 0:
            state['positions'][s]['be_floor'] = sts.BREAKEVEN_FLOOR_PCT if profit > sts.BREAKEVEN_FLOOR_PCT else 0.0
    left = sorted([(profit, s, price) for s, profit, price in rows if s not in closed])
    n_over = len(left) - sts.COUNTER_TREND_MAX
    for profit, s, price in left[:max(0, n_over)]:           # en dusuk (en cok zarardaki) once
        _close(s, price, 'REGIME_CUT')
    save_state(state)
    try:
        send_message(f"⚠️ {sts.REGIME_SYMBOL} Supertrend yönü {prev} → {reg}\n"
                     f"Ters yöndeki pozisyon: {len(rows)} | kapatılan: {len(closed)}" + (f" ({', '.join(closed)})" if closed else '') + "\n"
                     f"Kâr ≥ %{sts.REGIME_TAKE_PROFIT_PCT:g} olanlar kapatıldı, kârdaki diğerleri başabaşa çekildi, ters yön sınırı {sts.COUNTER_TREND_MAX}." + TG_DISCLAIMER)
    except Exception:
        pass


def st_manage_positions(state, now):
    """Acik kripto pozisyonlarini her turda (30 sn) yonetir; Supertrend stop'u kapanmis 1 saatlik mumlara bakar."""
    try:
        st_regime_flip_check(state, now)
    except Exception as e:
        print(f'ST REJIM | ERROR | {type(e).__name__}: {e}', flush=True)
    for symbol, p in list((state.get('positions') or {}).items()):
        if not _st_is_crypto_pos(state, symbol):
            continue
        try:
            df = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
            ind = df.iloc[:-1].copy().set_index('close_time')       # yalnizca kapanmis mumlar
            price = float(df.iloc[-1]['close'])
            sign = 1.0 if p['side'] == 'LONG' else -1.0
            profit = sign * (price - p['entry_price']) / p['entry_price'] * 100.0
            state.setdefault('watchlist_signals', {})[symbol] = {'price': price, 'final': p['side'], 'updated_at': now.isoformat()}
            p['peak_pct'] = max(float(p.get('peak_pct') or 0.0), profit)
            sts.update_atr_pct(p, ind, price)
            _fl = sts.pos_floor(p, p['peak_pct'])
            p['trail_active'] = _fl is not None
            p['trail_stop'] = (p['entry_price'] * (1 + sign * _fl / 100.0)) if _fl is not None else None
            _tgt = sts.TP_PCT if sts.TP_PCT > 0 else sts.next_lock_target(p['peak_pct'])
            p['tp'] = p['entry_price'] * (1 + sign * _tgt / 100.0)          # TP kapaliysa: bir sonraki kilit basamagi
            if sts.ST_STOP_MODE == 'flip':
                try:
                    _stx = sts.st_calc(ind, sts.ST_PERIOD, sts.ST_MULT)
                    _ln = float(_stx['supertrend'].iloc[-1]); _dr = int(_stx['supertrend_direction'].iloc[-1])
                    _wait_confirm = bool(p.get('st_intrabar')) and not p.get('st_confirmed') and _dr == 1   # mum-ici SHORT, donus henuz teyitsiz
                    if _ln == _ln and _ln > 0 and not _wait_confirm:
                        p['st_level'] = _ln; p['sl'] = _ln      # dinamik (trailing) stop: cizgi hareket ettikce stop da hareket eder
                except Exception:
                    pass
            raw = sts.check_exit(p, ind, price)
            if raw:
                exit_raw = p['tp'] if raw == 'TP' else price
                if raw == 'TRAIL_LOCK' and p.get('exit_info'):
                    _ei = p['exit_info']
                    _lvl = p['entry_price'] * (1 + sign * float(_ei['floor']) / 100.0)
                    _note = (f"Zirve kâr: %{float(_ei['peak']):.2f} · kilit seviyesi: %{float(_ei['floor']):.2f} ({_fmt_px(_lvl)}) · tetik anındaki fiyat: {_fmt_px(price)} (%{float(_ei['profit']):.2f})")
                    if sts.LOCK_FILL == 'floor':
                        exit_raw = _lvl                      # borsada durdurma emri gibi kilit seviyesinden dolum
                        _note += ' · çıkış kilit seviyesinden hesaplandı'
                    _EXIT_NOTES[symbol] = _note
                    print(f'ST LOCK EXIT | {symbol} | {_note}', flush=True)
                exit_symbol_position(state, symbol, exit_raw, _ST_REASON[raw], now, live_eligible=not (state['positions'].get(symbol) or {}).get('manual'))
                if raw == 'ST_STOP':
                    state.setdefault('st_rewatch', {})[symbol] = {'side': p['side'], 'since': now.isoformat()}
                if ((state.get('watchlist') or {}).get(symbol) or {}).get('st_auto'):
                    for k in ('watchlist', 'watchlist_signals'):
                        (state.get(k) or {}).pop(symbol, None)
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                print(f'ST MANAGE | Binance bekleme suresi aktif, kalan pozisyonlar bu turda atlandi ({symbol} ve sonrasi)', flush=True)
                break
            print(f'ST MANAGE | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
    save_state(state)


ST_REWATCH_HOURS = _env_float('ST_REWATCH_HOURS', 24.0)
ST_REENTRY_RELAX = os.environ.get('ST_REENTRY_RELAX', '1').strip().lower() not in ('0', 'false', 'off', 'no')   # stop sonrasi yeniden giriste LOW_VOLUME ve COUNTER_TREND_LIMIT atlanir


def st_reentry_check(state, now):
    """Supertrend stop'u ile kapanan coinleri her 1 saatlik mum kapanisinda izler (saat basi taramasini beklemez):
    stop sonrasi cizgi yeniden asilirsa/kirilirsa (yeni LONG/SHORT veya yeniden giris) pozisyon acar."""
    rewatch = state.get('st_rewatch') or {}
    for symbol, info in list(rewatch.items()):
        try:
            since = pd.Timestamp(info.get('since'))
            if (now - since).total_seconds() / 3600.0 > ST_REWATCH_HOURS:
                rewatch.pop(symbol, None)
                continue
            if symbol in (state.get('positions') or {}):
                rewatch.pop(symbol, None)
                continue
            if len(state.get('positions') or {}) >= ST_MAX_OPEN:
                break
            df = fetch_cached(symbol, 'USD_M', CRYPTO_INTERVAL, 300)
            ind = df.iloc[:-1].copy().set_index('close_time')
            # stop sonrasi izleme: yalnizca en son kapanan mum | elle eklenen (Robota Ekle): tarama ile ayni 'son 3 mum' kurali
            sig = sts.latest_entry_signal(ind)      # onay kurali: sinyalden CONFIRM_BARS mum sonra, arada ters donus yoksa
            if not sig or state.get('st_traded', {}).get(symbol) == pd.Timestamp(sig['signal_time']).isoformat():
                continue
            price = float(df.iloc[-1]['close'])
            s_in = {'side': sig['side'], 'kind': sig['kind'], 'signal_time': pd.Timestamp(sig['signal_time']).isoformat(),
                    'signal_close': sig['signal_close'], 'level': sig['level'], 'st': sig.get('st'), 'age_bars': sig['age_bars']}
            ok, why = sts.entry_allowed(s_in, price, ind, symbol=symbol)
            if ok:
                ok, why = st_extra_gate(state, symbol, s_in, price, relax=ST_REENTRY_RELAX)     # stop sonrasi donus: goreli hacim ve BTC yonu siniri uygulanmaz
            if not ok:
                print(f"ST REENTRY | {sig['side']} {symbol} atlandi: {why}", flush=True)
                log_rejected(state, symbol, 'REENTRY', s_in, price, why)       # stop sonrasi yeniden giris reddi de rejected_signals.csv'ye yazilir
                continue
            pc = ind['close'].shift(1)
            tr = pd.concat([ind['high'] - ind['low'], (ind['high'] - pc).abs(), (ind['low'] - pc).abs()], axis=1).max(axis=1)
            st_open_position(state, symbol, s_in, price, float(tr.ewm(alpha=1.0 / 14, adjust=False).mean().iloc[-1]), now)
        except Exception as e:
            if type(e).__name__ == 'BinanceCooldown':
                break
            print(f'ST REENTRY | ERROR | {symbol} | {type(e).__name__}: {e}', flush=True)
    state['st_rewatch'] = rewatch
    save_state(state)


def main():
    print('TEST32 PAPER TRADING | REAL MARKET DATA | NO REAL ORDERS', flush=True)
    print('VERSION | paper_trading 2026-11-17 st-only r21 | entry-quality + pullback-entry + entry-context-log | 1h-mode + hourly-scan + short-intrabar + btc-st-1h | 24h-min + btc-st-lock + wait-signal-drop + pump-filter + time-stop + idle-remove + auto-add + stop-remove + entry-wait + trend-sl + m15-exit', flush=True)
    _ib_txt = "açık" if sts.SHORT_INTRABAR else "kapalı"
    print(f'TIMEFRAME | kripto mum={CRYPTO_INTERVAL} | BTC yönü={BTC_REGIME_INTERVAL} | tarama her {SCAN_EVERY_MIN} dk (kapanmış mum) | LONG mum kapanışında, SHORT mum-içi={_ib_txt} | giriş puanı >= {CRYPTO_ENTRY_MIN_SCORE}/8 | BTC ST kilidi={BTC_ST_LOCK_INTERVAL} | trend stop={TREND_SL_INTERVAL}', flush=True)
    print(f'ENTRY GUARDS | BTC_LOCK={BTC_LOCK_MODE} (1h>={BTC_LOCK_1H_DROP_PCT}% / 4h>={BTC_LOCK_4H_DROP_PCT}% drop, release>-{BTC_LOCK_RELEASE_PCT}% after {BTC_LOCK_MIN_HOURS}h) | '
          f'LOSS_BRAKE={LOSS_BRAKE_MODE} ({LOSS_BRAKE_STOP_COUNT} stops/{LOSS_BRAKE_WINDOW_MIN:.0f}min -> pause {LOSS_BRAKE_PAUSE_HOURS:g}h)', flush=True)
    print(f'ENTRY GUARDS | DIRECTION_LIMIT={DIRECTION_LIMIT_MODE} (max {MAX_SAME_DIRECTION}) | LATE_ENTRY={LATE_ENTRY_MODE} (chase>{LATE_ENTRY_CHASE_ATR} / adverse>{LATE_ENTRY_ADVERSE_ATR} ATR) | '
          f'IDLE_REMOVE={IDLE_REMOVE_MODE} | STOP_REMOVE={STOP_REMOVE_MODE} | AUTO_ADD={AUTO_ADD_MODE} (en fazla {AUTO_ADD_MAX_PER_SCAN}/tarama, 24s değişim %{AUTO_ADD_MIN_CHANGE_PCT:g}..%{AUTO_ADD_MAX_CHANGE_PCT:g}) | ENTRY_WAIT={ENTRY_WAIT_MODE} | TREND_SL={TREND_SL_MODE} ({iv_label(TREND_SL_INTERVAL)} Supertrend dönüşü) | M15_EXIT={M15_EXIT_MODE} ({M15_EXIT_COUNT} ters 15dk sinyal) | BTC_ST_LOCK={BTC_ST_LOCK_MODE} ({iv_label(BTC_ST_LOCK_INTERVAL)}) | TIME_STOP={TIME_STOP_MODE} ({TIME_STOP_HOURS:.0f}s, kâr<${TIME_STOP_MIN_PNL_USD:.0f}) | LOSS_CAP=${MAX_LOSS_USD:.0f} | LOCK=${PROFIT_LOCK_ARM_USD:.0f}/${PROFIT_LOCK_USD:.0f} {PROFIT_LOCK_TIERS} | BREAKEVEN={BREAKEVEN_MODE} (+{BREAKEVEN_ATR} ATR, buffer {BREAKEVEN_BUFFER_ATR}) | EARLY_EXIT={EARLY_EXIT_MODE} (loss>{EARLY_EXIT_LOSS_ATR} ATR under BTC lock)', flush=True)
    threading.Thread(target=start_dashboard, daemon=True).start()
    threading.Thread(target=scanner_st15.background_loop, daemon=True).start()
    print(f'SUPERTREND | {CRYPTO_INTERVAL} | ATR {sts.ST_PERIOD} x {sts.ST_MULT} | BTC rejimi {BTC_REGIME_INTERVAL} ATR {sts.REGIME_ST_PERIOD} x {sts.REGIME_ST_MULT} | {SCAN_EVERY_MIN} dk tarama | TP {sts.tp_text()} | kar kilidi {sts.lock_tiers_text()}  '
          f'stop={sts.ST_STOP_MODE} | acil stop {sts.EMERGENCY_STOP_PCT:g} (0=kapali) | max mesafe %{sts.MAX_STOP_DIST_PCT:g} | en fazla {ST_MAX_OPEN} pozisyon', flush=True)
    state = load_state()
    if state.get('position'):
        p = state['position']
        print(f'STATE RESTORED | position={p.get("side")} {p.get("symbol")} | entry={float(p.get("entry_price", 0)):.4f} | equity={float(state.get("equity", STARTING_EQUITY)):.2f}', flush=True)
    else:
        print(f'STATE RESTORED | position=FLAT | equity={float(state.get("equity", STARTING_EQUITY)):.2f}', flush=True)
    # Verify Telegram at startup without sending a message. This is safe across
    # Railway restarts and cannot spam the chat.
    if os.environ.get('TELEGRAM_VERIFY_ON_START', 'true').strip().lower() in ('1','true','yes','on'):
        if verify_connection():
            state['telegram_verified_once'] = True
            save_state(state)
    while True:
        try:
            # Fresh reload every cycle (instead of reusing the in-memory dict):
            # the dashboard's watchlist add/remove endpoints write to the same
            # file from another thread, and without a reload here this loop's
            # next save would silently overwrite those changes.
            state = load_state()
            long_df = fetch(cfg.LONG_SYMBOL, 'COIN_M', 2, interval=CRYPTO_INTERVAL)     # yalniz fiyat gosterimi
            short_df = fetch(cfg.SHORT_SYMBOL, 'USD_M', 2, interval=CRYPTO_INTERVAL)
            now = datetime.now(timezone.utc)
            state['last_heartbeat'] = now.isoformat()
            # Daily Telegram report at 09:00 Europe/Istanbul. If the service restarts after 09:00,
            # send the missed report immediately, but never more than once per local calendar day.
            from zoneinfo import ZoneInfo
            tr_now = now.astimezone(ZoneInfo('Europe/Istanbul'))
            report_date = tr_now.date().isoformat()
            if tr_now.hour >= 9 and state.get('last_daily_report_date') != report_date:
                # Read current trade history before sending the report.
                report_trades = []
                if os.path.exists(TRADES_FILE):
                    try:
                        report_trades = pd.read_csv(TRADES_FILE).fillna('').to_dict('records')
                    except Exception:
                        report_trades = []
                msg = daily_report(state, report_trades, (tr_now.date()).isoformat())
                if send_message(msg):
                    state['last_daily_report_date'] = report_date
                    save_state(state)
                    print(f'TELEGRAM | daily report sent | {report_date} 09:00 Europe/Istanbul', flush=True)
            # Per-user LIVE trading daily reports (Telegram) — same 09:00
            # Europe/Istanbul trigger as the shared report above, but sent
            # individually to each linked user about their own real trades.
            # Wrapped so a failure here can never affect the trading loop.
            try:
                live_trading.maybe_send_daily_reports(now)
            except Exception as e:
                print(f'LIVE | ERROR | daily report | {type(e).__name__}: {e}', flush=True)
            # AI Trade Analyst — read-only, gated internally (weekly + min new trades).
            # Never touches position/config state; wrapped so a failure here can never
            # affect the trading loop.
            try:
                ai_analyst.maybe_run_analysis(state, now)
            except Exception as e:
                print(f'AI_ANALYST | ERROR | {type(e).__name__}: {e}', flush=True)
            state['market_prices'] = {
                'ETHUSDT': float(short_df.iloc[-1]['close']),
                'ETHUSD_PERP': float(long_df.iloc[-1]['close'])
            }
            state['market_price_time'] = now.isoformat()
            state['signals'] = {}      # eski 8-puan ETH sinyal karti kaldirildi
            save_state(state)

            # Manually-added watchlist symbols (from the scanner's "+ Ekle" button).
            # Crypto and US stock symbols each get a full, independent paper
            # position using the same strategy; BIST symbols are signal-only
            # (bist_scanner never trades).
            try:
                restore_orphaned_live_positions(state, now)
            except Exception as e:
                print(f'LIVE RESTORE | ERROR | {type(e).__name__}: {e}', flush=True)
            try:
                st_scan_and_trade(state, now)
                st_intrabar_short_check(state, now)
                st_manual_requests(state, now)
                st_manage_positions(state, now)
                st_reentry_check(state, now)
                save_state(state)
            except Exception as e:
                print(f'AUTO ADD | ERROR | {type(e).__name__}: {e}', flush=True)
            for wsym, w in list(state.get('watchlist', {}).items()):
                market = w.get('market')
                try:
                    if market == 'crypto':
                        pass          # kripto: st_scan_and_trade / st_manage_positions yonetir
                    elif market == 'us_stock':
                        run_us_stock_watchlist_symbol(state, wsym, now)
                except Exception as e:
                    if type(e).__name__ == 'BinanceCooldown':
                        # Binance asked us to slow down: skip the rest of this cycle
                        # (one log line instead of one per coin).
                        print(f'WATCHLIST | Binance bekleme süresi aktif, kalan semboller bu turda atlandı ({wsym} ve sonrası)', flush=True)
                        break
                    print(f'WATCHLIST ERROR | {wsym} | {type(e).__name__}: {e}', flush=True)
            sync_bist_watchlist_signals(state, now)

            time.sleep(POLL_SECONDS)
        except Exception as e:
            print(f'ERROR | {type(e).__name__}: {e}', flush=True)
            time.sleep(POLL_SECONDS)

if __name__ == '__main__':
    main()
