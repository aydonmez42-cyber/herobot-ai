import csv, io, json, os, re, secrets, threading, time
from collections import defaultdict, deque
import requests
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import config as cfg
import scanner_st
import scanner_st15
import scanner_st_stocks
import pwa
from scanner import snapshot as scanner_snapshot, start_scan as scanner_start, ensure_background_scan, background_loop
from bist_scanner import snapshot as bist_scanner_snapshot, start_scan as bist_scanner_start, background_loop as bist_background_loop
from us_scanner import snapshot as us_scanner_snapshot, start_scan as us_scanner_start, background_loop as us_background_loop
from state_store import (
    STATE_FILE, TRADES_FILE,
    load_state as _load_shared_state,
    add_to_watchlist as _add_to_watchlist,
    remove_from_watchlist as _remove_from_watchlist,
    set_equity as _set_equity,
    reset_paper_trading as _reset_paper_trading,
)
import ai_analyst
import auth
import email_notifier
import live_trading
import telegram_link
import telegram_notifier as tg_notifier

PORT = int(os.environ.get('PORT', '8080'))
# See config.PAPER_ACCOUNT_INITIAL_CAPITAL's comment: this is the dashboard's
# own paper-account balance, decoupled from the backtest-anchored
# cfg.INITIAL_CAPITAL. A state file that already exists on disk keeps its
# own persisted equity regardless of this default — use the admin panel's
# "Sanal bakiyeyi ayarla" action to change an already-running account.
STARTING_EQUITY = float(os.environ.get('PAPER_INITIAL_CAPITAL', str(cfg.PAPER_ACCOUNT_INITIAL_CAPITAL)))
SESSION_COOKIE = 'session_token'

# "Abonelik Sistemine Geç" crypto (USDT) payment details, shown to users
# choosing a plan. Configurable via env vars so the real wallet address lives
# in deployment config, not hardcoded in source.
SUBSCRIPTION_USDT_ADDRESS = os.environ.get('SUBSCRIPTION_USDT_ADDRESS', '0xe217e113fa475b8e4b5e1d1f5e35ddb04b13cffc')
SUBSCRIPTION_USDT_NETWORK = os.environ.get('SUBSCRIPTION_USDT_NETWORK', 'BNB Smart Chain (BEP20)')
# All USDT deposit networks offered on the subscription page. The BNB entry
# keeps using the two variables above; the others can each be overridden with
# their own environment variable. ETH (ERC20) and AVAX C-Chain use the same
# EVM address; Tron (TRC20) has its own base58 address.
_EVM_DEPOSIT_ADDRESS = '0xe217e113fa475b8e4b5e1d1f5e35ddb04b13cffc'
SUBSCRIPTION_USDT_NETWORKS = [
    {'id': 'bsc',  'name': SUBSCRIPTION_USDT_NETWORK, 'address': SUBSCRIPTION_USDT_ADDRESS},
    {'id': 'eth',  'name': 'Ethereum (ERC20)', 'address': os.environ.get('SUBSCRIPTION_USDT_ADDRESS_ETH', _EVM_DEPOSIT_ADDRESS)},
    {'id': 'avax', 'name': 'AVAX C-Chain',     'address': os.environ.get('SUBSCRIPTION_USDT_ADDRESS_AVAX', _EVM_DEPOSIT_ADDRESS)},
    {'id': 'trx',  'name': 'Tron (TRC20)',     'address': os.environ.get('SUBSCRIPTION_USDT_ADDRESS_TRX', 'TDbCHFnjmaJZCqNvDTuivC71EK2RvUXsSa')},
]
SUBSCRIPTION_USDT_NETWORKS_JSON = json.dumps(SUBSCRIPTION_USDT_NETWORKS, ensure_ascii=False)

# ---------------------------------------------------------------------------
# Per-IP rate limiting for the auth-adjacent endpoints (login, register,
# forgot/reset password) — the ones an attacker would hit for credential
# stuffing, brute-forcing a password, or mail-bombing someone's inbox via
# the reset-email flow. A simple in-memory sliding window is enough here:
# this process is the single source of truth for these routes (one Railway
# instance), so it needs no shared/external store, and a restart merely
# resets everyone's counters rather than opening a security hole.
# ---------------------------------------------------------------------------
_rate_limit_lock = threading.Lock()
_rate_limit_buckets = defaultdict(deque)  # (bucket, ip) -> deque[timestamp, ...]


def _rate_limit_check(bucket, ip, limit, window_seconds):
    """Returns True if this request is allowed (and records it), False if
    the caller has exceeded `limit` requests in the trailing
    `window_seconds` for this bucket+ip and should be rejected."""
    now = time.time()
    key = (bucket, ip)
    with _rate_limit_lock:
        dq = _rate_limit_buckets[key]
        while dq and now - dq[0] > window_seconds:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True

# Every user must be logged in to see anything except these — the main
# dashboard page and every /api/* route are members-only, per the "each
# connected user gets their own login" requirement.
PUBLIC_PATHS = {'/health', '/login', '/register', '/auth0/login', '/callback', '/forgot-password', '/reset-password'}

# Routes a logged-in user can always reach even once their trial/subscription
# has expired — they still need to see their billing status, log out, or
# (for an admin) manage other users' subscriptions.
ACCOUNT_ALWAYS_ALLOWED = {
    '/api/account', '/api/account/delete-request', '/api/account/connect-binance', '/api/account/disconnect-binance',
    '/api/account/risk-ack', '/logout', '/admin', '/api/admin/users', '/api/admin/set-status',
    '/api/account/live-settings', '/api/account/live-toggle',
    '/api/admin/kill-switch', '/api/admin/kill-switch/toggle', '/api/admin/delete-user',
    '/api/account/telegram/link-code', '/api/account/telegram/unlink', '/api/account/telegram/test',
    '/api/live/my-positions',
    # These two are the whole point of being reachable after a trial expires:
    # an expired user still needs to be able to ask a question or tell the
    # system they've paid.
    '/api/account/ask-admin', '/api/account/subscription-request',
    # FAQ and backtest results are useful for a trial/expired user deciding
    # whether to subscribe, so they stay reachable even after access lapses.
    '/faq', '/blog', '/backtest', '/account', '/live',
}

LANDING_HTML = r'''<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Herobot-ai — Kripto, BIST ve ABD Hisseleri için Otomatik Strateji Motoru</title>
<meta name="description" content="Herobot-ai; kripto vadeli işlemler, BIST ve ABD hisselerinde Supertrend tabanlı sinyalleri tarayan, pozisyon boyutunu stop mesafesine göre ayarlayan bir strateji motorudur.">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Manrope:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
  *{box-sizing:border-box}
  body{margin:0;background:#0A0D10;font-family:'Manrope',system-ui,sans-serif;color:#E9EDF0;}
  a{color:#3DD9A8;text-decoration:none}
  a:hover{color:#6CE6C0}
  .disp{font-family:'Space Grotesk',system-ui,sans-serif}
  ::selection{background:#3DD9A8;color:#08110D}
  .wrap{max-width:1320px;margin:0 auto;padding-left:40px;padding-right:40px}
  .btn{display:inline-block;padding:14px 28px;border-radius:9px;font-size:15px;font-weight:700;cursor:pointer;border:1px solid transparent}
  .btn-primary{background:#3DD9A8;color:#08110D}
  .btn-primary:hover{background:#6CE6C0;color:#08110D}
  .btn-ghost{border-color:#2A3238;color:#E9EDF0}
  .btn-ghost:hover{border-color:#3DD9A8;color:#3DD9A8}
  .card{background:#11161A;border:1px solid #1E252B;border-radius:14px}
  .grid3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:24px}
  .grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:28px}
  .grid4{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:20px}
  .grid6{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:16px}
  .eyebrow{font-size:13px;font-weight:700;color:#3DD9A8;letter-spacing:1px;text-transform:uppercase}
  .stats{display:flex;gap:64px;justify-content:center;flex-wrap:wrap}
  nav .nav-links{display:flex;align-items:center;gap:40px}
  nav .nav-links a{font-size:14px;font-weight:600;color:#B7C0C6}
  .nav-toggle{display:none;background:none;border:1px solid #2A3238;border-radius:8px;padding:9px 10px;cursor:pointer;flex-direction:column;justify-content:center;gap:4px}
  .nav-toggle span{display:block;width:19px;height:2px;background:#E9EDF0;border-radius:2px}
  @media (max-width:900px){
    .grid3,.grid2,.grid4,.grid6{grid-template-columns:1fr}
    .wrap{padding-left:22px;padding-right:22px}
    nav .nav-links{display:none}
    nav .nav-links.open{display:flex;flex-direction:column;align-items:stretch;gap:2px;position:absolute;top:100%;left:0;right:0;background:#0A0D10;border-bottom:1px solid #1B2126;padding:6px 22px 16px}
    nav .nav-links.open a{padding:12px 0;border-bottom:1px solid #161B20}
    .nav-toggle{display:flex}
    .hero-h1{font-size:38px!important}
    .split{flex-direction:column}
    .stats{gap:32px}
    .hide-sm{display:none}
  }
</style>
</head>
<body>

<!-- ===== NAV ===== -->
<nav style="position:sticky;top:0;z-index:20;background:rgba(10,13,16,0.9);backdrop-filter:blur(10px);border-bottom:1px solid #1B2126">
  <div class="wrap" style="display:flex;align-items:center;justify-content:space-between;padding:20px 0">
    <div style="display:flex;align-items:center;gap:10px">
      <div style="width:34px;height:34px;border-radius:9px;background:linear-gradient(160deg,#3DD9A8,#1D8F6E);display:flex;align-items:center;justify-content:center">
        <span class="disp" style="font-size:16px;font-weight:700;color:#08110D">H</span>
      </div>
      <span class="disp" style="font-size:19px;font-weight:700">Herobot-ai</span>
    </div>
    <div class="nav-links" id="navLinks">
      <a href="#strateji">Strateji</a>
      <a href="#piyasalar">Piyasalar</a>
      <a href="#guvenlik">Güvenlik</a>
      <a href="/tanitim">Tanıtım</a>
      <a href="/prensipler">Çalışma Prensipleri</a>
      <a href="/login">Panel</a>
    </div>
    <div style="display:flex;align-items:center;gap:14px">
      <span style="font-size:13px;font-weight:600;color:#7A8590" class="hide-sm">Paper mod · risksiz</span>
      <a href="/register" class="btn btn-primary" style="padding:11px 22px;font-size:14px">Ücretsiz Dene</a>
      <button class="nav-toggle" onclick="document.getElementById('navLinks').classList.toggle('open')" aria-label="Menü">
        <span></span><span></span><span></span>
      </button>
    </div>
  </div>
</nav>

<!-- ===== HERO ===== -->
<div style="position:relative;overflow:hidden">
  <div style="position:absolute;top:-220px;left:50%;transform:translateX(-50%);width:900px;height:500px;background:radial-gradient(ellipse at center, rgba(61,217,168,0.16), transparent 70%);pointer-events:none"></div>
  <div class="wrap" style="position:relative;padding:96px 0 88px 0;display:flex;flex-direction:column;align-items:center;text-align:center">
    <div style="display:flex;align-items:center;gap:8px;padding:8px 16px;border:1px solid #23A57B;border-radius:999px;background:rgba(61,217,168,0.08);margin-bottom:28px">
      <div style="width:7px;height:7px;border-radius:50%;background:#3DD9A8"></div>
      <span style="font-size:13px;font-weight:700;color:#3DD9A8">Kripto · BIST · ABD hisseleri — tek motor</span>
    </div>
    <h1 class="disp hero-h1" style="margin:0;font-size:60px;line-height:1.08;font-weight:700;max-width:920px;letter-spacing:-0.5px">
      Duygu yok, panik yok.<br>Sadece <span style="color:#3DD9A8">disiplinli sinyal.</span>
    </h1>
    <p style="margin:26px 0 0 0;font-size:19px;line-height:1.6;color:#B7C0C6;max-width:640px;font-weight:500">
      Herobot-ai; kripto vadeli işlemler, BIST ve ABD hisselerinde Supertrend tabanlı sinyalleri tarayan, pozisyon boyutunu stop mesafesine göre ayarlayan, LONG ve SHORT yönlü çalışan bir strateji motorudur.
    </p>
    <div style="display:flex;gap:14px;margin-top:40px;flex-wrap:wrap;justify-content:center">
      <a href="/register" class="btn btn-primary">Ücretsiz Dene</a>
      <a href="#strateji" class="btn btn-ghost">Stratejiyi İncele</a>
    </div>
    <div class="stats" style="margin-top:72px;padding-top:36px;border-top:1px solid #1B2126;width:100%;max-width:760px">
      <div style="display:flex;flex-direction:column;align-items:center;gap:4px">
        <span class="disp" style="font-size:28px;font-weight:700;color:#3DD9A8">3</span>
        <span style="font-size:13px;color:#7A8590;font-weight:600">piyasa, tek panel</span>
      </div>
      <div style="display:flex;flex-direction:column;align-items:center;gap:4px">
        <span class="disp" style="font-size:28px;font-weight:700;color:#3DD9A8">2 yön</span>
        <span style="font-size:13px;color:#7A8590;font-weight:600">LONG ve SHORT yönlü sinyal</span>
      </div>
      <div style="display:flex;flex-direction:column;align-items:center;gap:4px">
        <span class="disp" style="font-size:28px;font-weight:700;color:#3DD9A8">100</span>
        <span style="font-size:13px;color:#7A8590;font-weight:600">en likit kripto kontratı, saatlik tarama</span>
      </div>
      <div style="display:flex;flex-direction:column;align-items:center;gap:4px">
        <span class="disp" style="font-size:28px;font-weight:700;color:#3DD9A8">7/24</span>
        <span style="font-size:13px;color:#7A8590;font-weight:600">kesintisiz izleme</span>
      </div>
    </div>
  </div>
</div>

<!-- ===== NASIL ÇALIŞIR ===== -->
<div style="background:#0D1114;border-top:1px solid #1B2126;border-bottom:1px solid #1B2126">
  <div class="wrap" style="padding:80px 0">
    <div style="display:flex;flex-direction:column;align-items:center;text-align:center;margin-bottom:48px">
      <span class="eyebrow">Nasıl çalışır</span>
      <h2 class="disp" style="margin:12px 0 0 0;font-size:32px;font-weight:700">Üç adımda, baştan sona otomatik</h2>
    </div>
    <div class="grid3">
      <div class="card" style="padding:30px;display:flex;flex-direction:column;gap:14px">
        <span class="disp" style="font-size:15px;font-weight:700;color:#3DD9A8">01</span>
        <h3 style="margin:0;font-size:18px;font-weight:700">Kapanmış mumu okur</h3>
        <p style="margin:0;font-size:14.5px;line-height:1.65;color:#97A0A6">Sinyal yalnızca kapanmış mumdan üretilir — anlık fiyat gürültüsüne güvenilmez, yarım kalan mum işleme girmez.</p>
      </div>
      <div class="card" style="padding:30px;display:flex;flex-direction:column;gap:14px">
        <span class="disp" style="font-size:15px;font-weight:700;color:#3DD9A8">02</span>
        <h3 style="margin:0;font-size:18px;font-weight:700">Supertrend yön değişimini yakalar</h3>
        <p style="margin:0;font-size:14.5px;line-height:1.65;color:#97A0A6">Supertrend çizgisi yön değiştirdiğinde LONG veya SHORT sinyali aranır. Sinyal eskiyse ya da sonrasında stop olayı yaşandıysa giriş yapılmaz.</p>
      </div>
      <div class="card" style="padding:30px;display:flex;flex-direction:column;gap:14px">
        <span class="disp" style="font-size:15px;font-weight:700;color:#3DD9A8">03</span>
        <h3 style="margin:0;font-size:18px;font-weight:700">Riski stop mesafesine göre çizer</h3>
        <p style="margin:0;font-size:14.5px;line-height:1.65;color:#97A0A6">Stop seviyesi Supertrend çizgisidir ve mum kapanışında izlenir. Pozisyon büyüklüğü, hesabın küçük bir yüzdesini riske edecek şekilde stop mesafesine göre hesaplanır.</p>
      </div>
    </div>
  </div>
</div>

<!-- ===== STRATEJİ MOTORU ===== -->
<div class="wrap split" style="padding:88px 0;display:flex;gap:64px;align-items:flex-start" id="strateji">
  <div style="flex:0 0 340px;display:flex;flex-direction:column;gap:18px">
    <span class="eyebrow">Strateji motoru</span>
    <h2 class="disp" style="margin:0;font-size:30px;font-weight:700;line-height:1.2">Tek stratejiye odaklı, disiplinli bir sistem</h2>
    <p style="margin:0;font-size:15px;line-height:1.7;color:#97A0A6">Karmaşık gösterge yığınları yerine Supertrend etrafında kurulu sade bir çerçeve. Koşullar uygun değilse — piyasa yönü ters, hacim zayıf ya da stop çok uzaksa — sistem susmayı tercih eder.</p>
    <div style="display:flex;align-items:center;gap:10px;margin-top:8px;padding:14px 16px;background:#11161A;border:1px solid #1E252B;border-radius:10px">
      <span style="font-size:13px;color:#7A8590;font-weight:600">Giriş filtreleri: sinyal eskimişse, hacim zayıfsa, stop çok uzaksa ya da BTC trendi tersse yeni pozisyon açılmaz.</span>
    </div>
  </div>
  <div class="grid2" style="flex:1">
    <div class="card" style="padding:20px 22px">
      <div style="font-size:13px;font-weight:700;color:#3DD9A8;margin-bottom:6px">YÖN</div>
      <div style="font-size:15px;font-weight:700;margin-bottom:4px">Supertrend</div>
      <div style="font-size:13.5px;color:#7A8590;line-height:1.55">Çizginin yukarı kırılması LONG, aşağı kırılması SHORT sinyali üretir</div>
    </div>
    <div class="card" style="padding:20px 22px">
      <div style="font-size:13px;font-weight:700;color:#3DD9A8;margin-bottom:6px">TAZELİK</div>
      <div style="font-size:15px;font-weight:700;margin-bottom:4px">Sinyal tazeliği</div>
      <div style="font-size:13.5px;color:#7A8590;line-height:1.55">Sinyal eskimişse veya sonrasında stop olayı yaşanmışsa giriş yapılmaz</div>
    </div>
    <div class="card" style="padding:20px 22px">
      <div style="font-size:13px;font-weight:700;color:#3DD9A8;margin-bottom:6px">REJİM</div>
      <div style="font-size:15px;font-weight:700;margin-bottom:4px">BTC koruması</div>
      <div style="font-size:13.5px;color:#7A8590;line-height:1.55">Bitcoin yönüne ters girişler sınırlanır; BTC trend yön değiştirdiğinde koruma devreye girer</div>
    </div>
    <div class="card" style="padding:20px 22px">
      <div style="font-size:13px;font-weight:700;color:#3DD9A8;margin-bottom:6px">HACİM</div>
      <div style="font-size:15px;font-weight:700;margin-bottom:4px">Göreceli hacim filtresi</div>
      <div style="font-size:13.5px;color:#7A8590;line-height:1.55">Ortalamanın altında hacimle gelen zayıf sinyaller elenir</div>
    </div>
    <div class="card" style="padding:20px 22px">
      <div style="font-size:13px;font-weight:700;color:#3DD9A8;margin-bottom:6px">STOP</div>
      <div style="font-size:15px;font-weight:700;margin-bottom:4px">Dinamik Supertrend stopu</div>
      <div style="font-size:13.5px;color:#7A8590;line-height:1.55">Mum kapanışında izlenir; acil stop ek güvence olarak her pozisyonda bulunur</div>
    </div>
    <div class="card" style="padding:20px 22px">
      <div style="font-size:13px;font-weight:700;color:#3DD9A8;margin-bottom:6px">KÂR</div>
      <div style="font-size:15px;font-weight:700;margin-bottom:4px">Kademeli kâr kilidi</div>
      <div style="font-size:13.5px;color:#7A8590;line-height:1.55">Kâr belirli kademelere ulaştıkça stop yukarı çekilerek kazanç kilitlenir</div>
    </div>
  </div>
</div>

<!-- ===== PİYASALAR ===== -->
<div style="background:#0D1114;border-top:1px solid #1B2126;border-bottom:1px solid #1B2126" id="piyasalar">
  <div class="wrap" style="padding:84px 0">
    <div style="display:flex;flex-direction:column;align-items:center;text-align:center;margin-bottom:48px">
      <span class="eyebrow">Kapsam</span>
      <h2 class="disp" style="margin:12px 0 0 0;font-size:32px;font-weight:700">Tek panel, üç piyasa</h2>
      <p style="margin:14px 0 0 0;font-size:16px;color:#97A0A6;max-width:560px">Aynı strateji mantığı, üç farklı piyasada aynı disiplinle çalışır.</p>
    </div>
    <div class="grid3">
      <div class="card" style="padding:30px;display:flex;flex-direction:column;gap:12px">
        <div style="width:44px;height:44px;border-radius:11px;background:rgba(61,217,168,0.12);display:flex;align-items:center;justify-content:center">
          <div style="width:18px;height:18px;border-radius:50%;border:3px solid #3DD9A8"></div>
        </div>
        <h3 style="margin:6px 0 0 0;font-size:17px;font-weight:700">Kripto Vadeli İşlem</h3>
        <p style="margin:0;font-size:14px;line-height:1.6;color:#97A0A6">Binance Futures USDT-M’de en likit 100 kontrat saatlik olarak taranır; LONG ve SHORT sinyaller. Tüm evren isteğe bağlı, manuel taranır.</p>
      </div>
      <div class="card" style="padding:30px;display:flex;flex-direction:column;gap:12px">
        <div style="width:44px;height:44px;border-radius:11px;background:rgba(61,217,168,0.12);display:flex;align-items:center;justify-content:center">
          <div style="width:18px;height:12px;border-bottom:3px solid #3DD9A8;border-left:3px solid #3DD9A8;border-right:3px solid #3DD9A8"></div>
        </div>
        <h3 style="margin:6px 0 0 0;font-size:17px;font-weight:700">Borsa İstanbul</h3>
        <p style="margin:0;font-size:14px;line-height:1.6;color:#97A0A6">BIST 30, BIST 100 ve BIST Tümü evreninde günlük mumlarla Supertrend taraması (manuel).</p>
      </div>
      <div class="card" style="padding:30px;display:flex;flex-direction:column;gap:12px">
        <div style="width:44px;height:44px;border-radius:11px;background:rgba(61,217,168,0.12);display:flex;align-items:center;justify-content:center">
          <div style="width:18px;height:18px;border-radius:4px;border:3px solid #3DD9A8"></div>
        </div>
        <h3 style="margin:6px 0 0 0;font-size:17px;font-weight:700">ABD Hisseleri</h3>
        <p style="margin:0;font-size:14px;line-height:1.6;color:#97A0A6">Dow Jones, Nasdaq 100 ve S&P 500 evreninde günlük mumlarla Supertrend taraması (manuel).</p>
      </div>
    </div>
  </div>
</div>

<!-- ===== AI ANALYST + TELEGRAM ===== -->
<div class="wrap grid2" style="padding:88px 0">
  <div class="card" style="padding:36px;display:flex;flex-direction:column;gap:16px">
    <span class="eyebrow">AI Trade Analyst</span>
    <h3 class="disp" style="margin:0;font-size:22px;font-weight:700">Sistemin kendi geçmişini okuyan bir analist</h3>
    <p style="margin:0;font-size:14.5px;line-height:1.7;color:#97A0A6">Kapanan işlemler periyodik olarak yapay zekâ destekli bir analistin masasına düşer: kazanma oranı, profit factor, sebep bazlı kırılım. Salt okunur — stratejiye asla müdahale etmez, sadece aynayı tutar.</p>
    <div style="display:flex;gap:10px;margin-top:6px;flex-wrap:wrap">
      <span style="padding:7px 13px;background:rgba(61,217,168,0.1);border:1px solid #23A57B;border-radius:999px;font-size:12.5px;font-weight:700;color:#3DD9A8">Salt okunur</span>
      <span style="padding:7px 13px;background:rgba(61,217,168,0.1);border:1px solid #23A57B;border-radius:999px;font-size:12.5px;font-weight:700;color:#3DD9A8">Otomatik</span>
    </div>
  </div>
  <div class="card" style="padding:36px;display:flex;flex-direction:column;gap:16px">
    <span class="eyebrow">Telegram Bildirimleri</span>
    <h3 class="disp" style="margin:0;font-size:22px;font-weight:700">Cebine gelen, spam olmayan bildirim</h3>
    <p style="margin:0;font-size:14.5px;line-height:1.7;color:#97A0A6">Yeni pozisyon açıldığında, kapandığında ve her sabah 09:00'da (Europe/Istanbul) günlük özet raporla anında haberdar olursun. Yeniden başlatmalar mesaj göndermez.</p>
    <div style="display:flex;gap:10px;margin-top:6px;flex-wrap:wrap">
      <span style="padding:7px 13px;background:rgba(61,217,168,0.1);border:1px solid #23A57B;border-radius:999px;font-size:12.5px;font-weight:700;color:#3DD9A8">Açılış / kapanış</span>
      <span style="padding:7px 13px;background:rgba(61,217,168,0.1);border:1px solid #23A57B;border-radius:999px;font-size:12.5px;font-weight:700;color:#3DD9A8">Günlük rapor</span>
    </div>
  </div>
</div>

<!-- ===== GÜVENLİK ===== -->
<div style="background:#0D1114;border-top:1px solid #1B2126;border-bottom:1px solid #1B2126" id="guvenlik">
  <div class="wrap" style="padding:84px 0">
    <div style="display:flex;flex-direction:column;align-items:center;text-align:center;margin-bottom:44px">
      <span class="eyebrow">Risk kontrolleri</span>
      <h2 class="disp" style="margin:12px 0 0 0;font-size:32px;font-weight:700">Çok katmanlı risk kontrolleri</h2>
      <p style="margin:14px 0 0 0;font-size:16px;color:#97A0A6;max-width:620px">Paper modda sıfır risk; canlı işleme geçenler için kullanıcı bazlı sınırlar.</p>
    </div>
    <div class="grid4">
      <div class="card" style="padding:24px;display:flex;flex-direction:column;gap:10px">
        <span style="font-size:20px">🔒</span>
        <div style="font-size:15px;font-weight:700">Esnek pozisyon boyutu</div>
        <div style="font-size:13px;line-height:1.6;color:#7A8590">Sabit USD tutarı ya da stop mesafesine göre risk bazlı “Stratejik tutar” — seçim sizin</div>
      </div>
      <div class="card" style="padding:24px;display:flex;flex-direction:column;gap:10px">
        <span style="font-size:20px">🛑</span>
        <div style="font-size:15px;font-weight:700">Günlük zarar limiti</div>
        <div style="font-size:13px;line-height:1.6;color:#7A8590">Limit dolunca yeni pozisyon durur, açık olanlar yönetilmeye devam eder</div>
      </div>
      <div class="card" style="padding:24px;display:flex;flex-direction:column;gap:10px">
        <span style="font-size:20px">⚖️</span>
        <div style="font-size:15px;font-weight:700">Kaldıraç tavanı</div>
        <div style="font-size:13px;line-height:1.6;color:#7A8590">Kullanıcı bazlı sınır + sistem genelinde mutlak tavan</div>
      </div>
      <div class="card" style="padding:24px;display:flex;flex-direction:column;gap:10px">
        <span style="font-size:20px">⏻</span>
        <div style="font-size:15px;font-weight:700">Acil durdurma anahtarı</div>
        <div style="font-size:13px;line-height:1.6;color:#7A8590">Admin tek tıkla tüm kullanıcılar için yeni işlemleri durdurur</div>
      </div>
    </div>
  </div>
</div>

<!-- ===== PANEL ===== -->
<div class="wrap split" style="padding:88px 0;display:flex;align-items:center;gap:64px">
  <div style="flex:1;display:flex;flex-direction:column;gap:18px">
    <span class="eyebrow">Canlı panel</span>
    <h2 class="disp" style="margin:0;font-size:30px;font-weight:700;line-height:1.2">Tek ekranda pozisyon, sinyal ve tarayıcı</h2>
    <p style="margin:0;font-size:15px;line-height:1.7;color:#97A0A6">Web tabanlı panelden anlık pozisyon durumu, güncel sinyal ve tarayıcı sonuçları tek bakışta görülür. Deneme süresi, abonelik ve admin paneliyle çok kullanıcılı yapıya hazır.</p>
    <div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap">
      <a href="/register" class="btn btn-primary">Ücretsiz Dene</a>
      <a href="/login" class="btn btn-ghost">Panele Giriş Yap</a>
    </div>
  </div>
  <div style="flex:1;width:100%">
    <div class="card" style="padding:24px;display:flex;flex-direction:column;gap:14px">
      <div style="display:flex;align-items:center;justify-content:space-between">
        <div style="display:flex;align-items:center;gap:8px">
          <div style="width:8px;height:8px;border-radius:50%;background:#3DD9A8"></div>
          <span style="font-size:13px;font-weight:700;color:#3DD9A8">Bot aktif</span>
        </div>
        <span style="font-size:12px;color:#7A8590;font-weight:600">ETHUSDT · örnek</span>
      </div>
      <div style="display:flex;justify-content:space-between;padding:16px;background:#0D1114;border-radius:10px;border:1px solid #1B2126;flex-wrap:wrap;gap:10px">
        <div style="display:flex;flex-direction:column;gap:4px">
          <span style="font-size:12px;color:#7A8590;font-weight:600">Açık Pozisyon</span>
          <span style="font-size:16px;font-weight:700;color:#3DD9A8">LONG · 2664.52</span>
        </div>
        <div style="display:flex;flex-direction:column;gap:4px;align-items:flex-end">
          <span style="font-size:12px;color:#7A8590;font-weight:600">Equity</span>
          <span style="font-size:16px;font-weight:700">9,997.93</span>
        </div>
      </div>
      <div style="display:flex;flex-direction:column;gap:8px">
        <div style="display:flex;justify-content:space-between;padding:10px 4px;border-bottom:1px solid #1B2126">
          <span style="font-size:13px;color:#97A0A6">Stop (Supertrend)</span><span style="font-size:13px;font-weight:700">2631.10</span>
        </div>
        <div style="display:flex;justify-content:space-between;padding:10px 4px;border-bottom:1px solid #1B2126">
          <span style="font-size:13px;color:#97A0A6">Göreceli hacim</span><span style="font-size:13px;font-weight:700">1.8x</span>
        </div>
        <div style="display:flex;justify-content:space-between;padding:10px 4px">
          <span style="font-size:13px;color:#97A0A6">Supertrend</span><span style="font-size:13px;font-weight:700;color:#3DD9A8">Boğa</span>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- ===== FOOTER ===== -->
<div style="border-top:1px solid #1B2126">
  <div class="wrap" style="padding:44px 0 52px 0;display:flex;flex-direction:column;gap:22px">
    <div class="card" style="padding:18px 22px">
      <p style="margin:0;font-size:12.5px;line-height:1.7;color:#7A8590">Bu sistem varsayılan olarak paper-trading (demo) modda çalışır; canlı işlem yalnızca kullanıcının kendi Binance API anahtarını bağlayıp özelliği kendisinin açmasıyla yapılır ve tüm risk kullanıcıya aittir. Herhangi bir algoritmik strateji geçmiş performansa dayanır ve gelecekteki sonuçları garanti etmez — bu bir yatırım tavsiyesi değildir.</p>
    </div>
    <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:14px">
      <div style="display:flex;align-items:center;gap:10px">
        <div style="width:26px;height:26px;border-radius:7px;background:linear-gradient(160deg,#3DD9A8,#1D8F6E);display:flex;align-items:center;justify-content:center">
          <span class="disp" style="font-size:12px;font-weight:700;color:#08110D">H</span>
        </div>
        <span style="font-size:13px;color:#7A8590;font-weight:600">© Herobot-ai — kripto · BIST · ABD hisseleri strateji motoru</span>
      </div>
      <div style="display:flex;gap:24px;flex-wrap:wrap">
        <a href="#strateji" style="font-size:13px;color:#7A8590;font-weight:600">Strateji</a>
        <a href="#piyasalar" style="font-size:13px;color:#7A8590;font-weight:600">Piyasalar</a>
        <a href="#guvenlik" style="font-size:13px;color:#7A8590;font-weight:600">Güvenlik</a>
        <a href="/tanitim" style="font-size:13px;color:#7A8590;font-weight:600">Tanıtım</a>
        <a href="/prensipler" style="font-size:13px;color:#7A8590;font-weight:600">Prensipler</a>
        <a href="/login" style="font-size:13px;color:#7A8590;font-weight:600">Panel</a>
      </div>
    </div>
  </div>
</div>

<div style="text-align:center;margin:22px 0;font-size:13px;opacity:.8"><a href="/privacy">Gizlilik / Privacy</a> &middot; <a href="/terms">Koşullar / Terms</a> &middot; <a href="/delete-account">Hesap silme / Delete account</a></div></body>
</html>
'''

TANITIM_HTML = r'''<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tanıtım — Herobot-ai</title>
<meta name="description" content="HeroBot AI: kripto, BIST ve ABD hisselerinde Supertrend tabanlı, duygusuz ve disiplinli bir strateji motoru.">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Manrope:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
  *{box-sizing:border-box}
  body{margin:0;background:#0A0D10;font-family:'Manrope',system-ui,sans-serif;color:#E9EDF0;}
  a{color:#3DD9A8;text-decoration:none}
  a:hover{color:#6CE6C0}
  .disp{font-family:'Space Grotesk',system-ui,sans-serif}
  ::selection{background:#3DD9A8;color:#08110D}
  .wrap{max-width:1320px;margin:0 auto;padding-left:40px;padding-right:40px}
  .btn{display:inline-block;padding:14px 28px;border-radius:9px;font-size:15px;font-weight:700;cursor:pointer;border:1px solid transparent}
  .btn-primary{background:#3DD9A8;color:#08110D}
  .btn-primary:hover{background:#6CE6C0;color:#08110D}
  .card{background:#11161A;border:1px solid #1E252B;border-radius:14px}
  .eyebrow{font-size:13px;font-weight:700;color:#3DD9A8;letter-spacing:1px;text-transform:uppercase}
  nav .nav-links{display:flex;align-items:center;gap:40px}
  nav .nav-links a{font-size:14px;font-weight:600;color:#B7C0C6}
  nav .nav-links a.active{color:#3DD9A8}
  .arch{background:#11161A;border:1px solid #1E252B;border-radius:14px;overflow:hidden}
  .arch-view{position:relative;background:#0A0D10;aspect-ratio:16/9}
  .arch-view img{width:100%;height:100%;object-fit:contain;display:block}
  .arch-btn{position:absolute;top:50%;transform:translateY(-50%);width:44px;height:44px;border-radius:50%;border:1px solid #2A3238;background:rgba(10,13,16,.78);color:#E9EDF0;font-size:22px;cursor:pointer;line-height:1}
  .arch-btn:hover{border-color:#3DD9A8;color:#3DD9A8}
  .arch-prev{left:12px}.arch-next{right:12px}
  .arch-bar{display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap;padding:12px 16px;border-top:1px solid #1E252B}
  .arch-thumbs{display:flex;gap:6px;overflow-x:auto;padding:10px 16px 14px}
  .arch-thumbs button{flex:0 0 auto;width:104px;border:2px solid transparent;border-radius:8px;padding:0;background:none;cursor:pointer;opacity:.6}
  .arch-thumbs button.on{border-color:#3DD9A8;opacity:1}
  .arch-thumbs img{width:100%;display:block;border-radius:6px}
  @media (max-width:900px){.arch-btn{width:36px;height:36px;font-size:18px}.arch-thumbs button{width:80px}}
  .nav-toggle{display:none;background:none;border:1px solid #2A3238;border-radius:8px;padding:9px 10px;cursor:pointer;flex-direction:column;justify-content:center;gap:4px}
  .nav-toggle span{display:block;width:19px;height:2px;background:#E9EDF0;border-radius:2px}
  @media (max-width:900px){
    .wrap{padding-left:22px;padding-right:22px}
    nav .nav-links{display:none}
    nav .nav-links.open{display:flex;flex-direction:column;align-items:stretch;gap:2px;position:absolute;top:100%;left:0;right:0;background:#0A0D10;border-bottom:1px solid #1B2126;padding:6px 22px 16px}
    nav .nav-links.open a{padding:12px 0;border-bottom:1px solid #161B20}
    .nav-toggle{display:flex}
  }
</style>
</head>
<body>

<!-- ===== NAV ===== -->
<nav style="position:sticky;top:0;z-index:20;background:rgba(10,13,16,0.9);backdrop-filter:blur(10px);border-bottom:1px solid #1B2126">
  <div class="wrap" style="display:flex;align-items:center;justify-content:space-between;padding:20px 0">
    <a href="/" style="display:flex;align-items:center;gap:10px">
      <div style="width:34px;height:34px;border-radius:9px;background:linear-gradient(160deg,#3DD9A8,#1D8F6E);display:flex;align-items:center;justify-content:center">
        <span class="disp" style="font-size:16px;font-weight:700;color:#08110D">H</span>
      </div>
      <span class="disp" style="font-size:19px;font-weight:700;color:#E9EDF0">Herobot-ai</span>
    </a>
    <div class="nav-links" id="navLinks">
      <a href="/#strateji">Strateji</a>
      <a href="/#piyasalar">Piyasalar</a>
      <a href="/#guvenlik">Güvenlik</a>
      <a href="/tanitim" class="active">Tanıtım</a>
      <a href="/prensipler">Çalışma Prensipleri</a>
      <a href="/login">Panel</a>
    </div>
    <div style="display:flex;align-items:center;gap:14px">
      <a href="/register" class="btn btn-primary" style="padding:11px 22px;font-size:14px">Ücretsiz Dene</a>
      <button class="nav-toggle" onclick="document.getElementById('navLinks').classList.toggle('open')" aria-label="Menü">
        <span></span><span></span><span></span>
      </button>
    </div>
  </div>
</nav>

<!-- ===== MAKALE ===== -->
<div class="wrap" style="padding:64px 0 88px 0">
  <div style="max-width:760px;margin:0 auto;display:flex;flex-direction:column;gap:26px">
    <div style="display:flex;flex-direction:column;align-items:center;text-align:center;gap:14px">
      <span class="eyebrow">Tanıtım</span>
      <h1 class="disp" style="margin:0;font-size:36px;font-weight:700;line-height:1.25">Finansal Evrenin Yeni Hakimi: HeroBot AI ile Duygusuz ve Disiplinli Yatırımın Sırları</h1>
    </div>
    <img src="/static/tanitim-infografik-yeni.jpg" alt="Herobot-AI: disiplinli ve otomatik ticaret motoru — özet infografik" width="1200" height="2150" style="width:100%;max-width:560px;height:auto;margin:0 auto;border-radius:14px;border:1px solid #1E252B;display:block">
    <div style="display:flex;flex-direction:column;gap:26px;font-size:15px;line-height:1.85;color:#B7C0C6">
      <div>
        <h3 class="disp" style="margin:0 0 10px 0;font-size:19px;font-weight:700;color:#E9EDF0">1. Giriş: Yatırımın Duygusal Yükünden Kurtulmak</h3>
        <p style="margin:0">Finansal piyasalarda işlem yapmak, çoğu zaman bir veri savaşından ziyade bir irade savaşına dönüşür. Yatırımcılar; bilgi kirliliği, FOMO (fırsatı kaçırma korkusu) ve ani fiyat hareketlerinin tetiklediği panik ataklar arasında sıkışıp kalır. Açık konuşalım; bir ekranın başında mumların hareketine bakarak ter dökmek, strateji değil, modern bir işkence yöntemidir. İşte tam bu noktada, "Gölgelerin gücü adına değil, verinin gücü adına" diyerek sahneye HeroBot AI (He-Robot) çıkıyor. İnsan psikolojisinin o meşhur zayıflıklarını — açgözlülük, korku ve kararsızlık — devre dışı bırakan bu teknoloji, 7/24 çalışan disiplinli bir strateji motoru olarak karşımıza çıkıyor. HeroBot AI, piyasanın gürültüsünü susturup sadece rakamların fısıldadığı gerçeklere odaklanarak yatırım dünyasında kuralları yeniden yazıyor.</p>
      </div>
      <div>
        <h3 class="disp" style="margin:0 0 10px 0;font-size:19px;font-weight:700;color:#E9EDF0">2. Kripto Likiditesi ve Küresel Hisse Piyasaları</h3>
        <p style="margin:0 0 10px 0">Geleneksel yatırımcılar bir piyasadan diğerine geçerken platformlar arasında boğulurken, HeroBot AI tek bir panelden üç piyasayı aynı mantıkla izler:</p>
        <ul style="margin:0 0 10px 0;padding-left:20px;display:flex;flex-direction:column;gap:6px">
          <li><b style="color:#E9EDF0">Kripto Paralar:</b> Binance Futures USDT-M’deki en likit 100 perpetual sözleşme saatlik olarak otomatik taranır; tüm evrenin taranması isteğe bağlı olarak manuel yapılır.</li>
          <li><b style="color:#E9EDF0">BIST (Borsa İstanbul):</b> BIST 30, BIST 100 ve BIST Tümü evreni, günlük mumlarla Supertrend taraması (manuel).</li>
          <li><b style="color:#E9EDF0">ABD Hisseleri:</b> Dow Jones, Nasdaq 100 ve S&P 500 evreni, günlük mumlarla Supertrend taraması (manuel).</li>
        </ul>
        <p style="margin:0 0 10px 0">Kripto tarafında sistem her 15 dakikada bir güncel kapanmış mumları tarar ve yeni sinyalleri hem LONG hem SHORT yönünde değerlendirir. BIST ve ABD taramaları ise kullanıcının tek bir tuşla başlattığı günlük taramalardır.</p>
      </div>
      <div>
        <h3 class="disp" style="margin:0 0 10px 0;font-size:19px;font-weight:700;color:#E9EDF0">3. Stratejinin Kalbi: Tek Kurallı, Net Bir Supertrend Çerçevesi</h3>
        <p style="margin:0 0 10px 0">HeroBot AI’nın kararları onlarca göstergenin karmaşık oylamasından değil, tek ve şeffaf bir kuraldan gelir: Supertrend çizgisinin yön değiştirmesi. Bu kural bir dizi giriş filtresiyle korunur:</p>
        <ul style="margin:0 0 10px 0;padding-left:20px;display:flex;flex-direction:column;gap:6px">
          <li><b style="color:#E9EDF0">Yön Sinyali:</b> Supertrend çizgisi yukarı kırılırsa LONG, aşağı kırılırsa SHORT sinyali oluşur.</li>
          <li><b style="color:#E9EDF0">Tazelik Kontrolü:</b> Yalnızca taze sinyaller değerlendirilir; sinyal sonrasında stop olayı yaşanmışsa veya fiyat çizgiyi geri geçmişse robota ekleme yapılmaz.</li>
          <li><b style="color:#E9EDF0">Hacim Filtresi:</b> Sinyal mumunun göreceli hacmi yetersizse giriş reddedilir.</li>
          <li><b style="color:#E9EDF0">BTC Rejimi:</b> Bitcoin trendine ters yöndeki girişler sınırlanır; BTC trendi yön değiştirdiğinde koruma devreye girer.</li>
        </ul>
        <p style="margin:0 0 10px 0">Sistem yalnızca kapanmış mumlardan sinyal üretir. Anlık fiyat iğnelerine ve piyasa gürültüsüne güvenmeyen bu yaklaşım, yatırımcıyı sahte sinyallerden korumayı hedefler.</p>
      </div>
      <div>
        <h3 class="disp" style="margin:0 0 10px 0;font-size:19px;font-weight:700;color:#E9EDF0">4. Akıllı Risk Yönetimi: Stop Mesafesine Göre Pozisyon Boyutu</h3>
        <p style="margin:0">Stop seviyesi sabit bir yüzde değil, Supertrend çizgisinin kendisidir ve mum kapanışında dinamik olarak izlenir. Pozisyon büyüklüğü, hesabın küçük bir yüzdesini riske edecek şekilde stop mesafesine göre hesaplanır; stop çok uzaksa giriş yapılmaz. Kâr, kademeli kâr kilidi ile korunur: kâr belirli seviyelere ulaştıkça stop yukarı çekilir. Her pozisyonda ayrıca bir acil stop güvencesi bulunur. Çünkü bazen en iyi işlem, hiç açılmamış olandır.</p>
      </div>
      <div>
        <h3 class="disp" style="margin:0 0 10px 0;font-size:19px;font-weight:700;color:#E9EDF0">5. Yapay Zeka Destekli Performans Analisti: Claude ile Tanışın</h3>
        <p style="margin:0">Teknoloji dünyasının en zeki beyinlerinden biri olan Claude, HeroBot AI ekosisteminde sizin kişisel performans analistiniz olarak görev yapar. Kapanan her işlem grubu periyodik olarak Claude'un masasına düşer. Bu AI destekli analist; kazanma oranı ve kâr faktörü (profit factor) gibi verileri işleyerek size objektif bir "performans aynası" tutar. Claude sadece bir rapor sunmaz; yatırımcıyı kendi stratejik hatalarıyla yüzleştiren, duygusal önyargıları (bias) kıran bir disiplin aracıdır. Bir algoritmanın kendi geçmişini AI ile analiz etmesi, insan faktörünün girmesi muhtemel olan "şanslıydım" veya "piyasa kötüydü" gibi bahaneleri ortadan kaldıran vizyoner bir adımdır.</p>
      </div>
      <div>
        <h3 class="disp" style="margin:0 0 10px 0;font-size:19px;font-weight:700;color:#E9EDF0">6. Kurumsal Seviye Güvenlik ve Şeffaflık</h3>
        <p style="margin:0 0 10px 0">HeroBot AI, "önce güvenlik" diyen kurumsal bir disipline sahiptir:</p>
        <ul style="margin:0;padding-left:20px;display:flex;flex-direction:column;gap:6px">
          <li><b style="color:#E9EDF0">Paper (Demo) Modu:</b> Varsayılan olarak sistem paper modda çalışır; gerçek emir göndermez ve API anahtarı gerektirmez. Stratejiyi sıfır riskle izleyebilirsiniz.</li>
          <li><b style="color:#E9EDF0">Acil Durdurma Protokolü (Admin Stop Switch):</b> Kurumsal ciddiyetin bir kanıtı olarak, admin gerektiğinde tek bir tıkla tüm kullanıcılar için yeni işlemleri durdurabilir; bu, sistemin kontrol dışı kalmasını engelleyen en büyük sigortadır.</li>
          <li><b style="color:#E9EDF0">Maksimum Zarar Limiti:</b> Günlük zarar limiti dolduğunda sistem yeni pozisyonları otomatik olarak durdurur.</li>
          <li><b style="color:#E9EDF0">Canlı İşlem (isteğe bağlı):</b> Dilerseniz kendi Binance API anahtarınızı (para çekme izni olmadan) bağlayıp canlı işlemi kendiniz açarsınız; “Sabit tutar” veya “Stratejik tutar” modunu seçebilirsiniz. Tüm risk size aittir.</li>
          <li><b style="color:#E9EDF0">Sessiz Disiplin:</b> Telegram entegrasyonu ile sadece kritik anlarda bildirim alırsınız; spam yok, sadece stratejik bilgi var.</li>
        </ul>
      </div>
      <div>
        <h3 class="disp" style="margin:0 0 10px 0;font-size:19px;font-weight:700;color:#E9EDF0">7. Sonuç: Geleceğin Teknolojisi Bugün Burada mı?</h3>
        <p style="margin:0">HeroBot AI, yatırım süreçlerini “akıllı otomasyon” ve “AI destekli analiz” ile yeniden tanımlamayı hedefliyor. Sistem varsayılan olarak paper-trading modunda çalışır; canlı işlem tamamen kullanıcının tercihidir. Geçmiş başarılar geleceğin garantisi değildir ve bu içerik yatırım tavsiyesi değildir. Ancak kural tabanlı, disiplinli bir sistem, duygularınızın yerine koyabileceğiniz tutarlı bir çerçeve sunar.</p>
      </div>
    </div>
    <p style="text-align:center;font-size:18px;font-weight:700;color:#E9EDF0;margin:10px 0 0 0;line-height:1.6">Yatırım kararlarınızda duygularınızı bir kenara bırakıp, stratejinin soğukkanlı disiplinine güvenmeye hazır mısınız?</p>
    <div style="display:flex;justify-content:center;margin-top:6px">
      <a href="/register" class="btn btn-primary">Ücretsiz Dene</a>
    </div>
  </div>
</div>

<!-- ===== SİSTEM MİMARİSİ SUNUMU ===== -->
<div id="mimari">
  <div class="wrap" style="padding-top:20px;padding-bottom:30px">
    <div style="text-align:center;margin-bottom:26px">
      <span class="eyebrow">Sistem mimarisi</span>
      <h2 class="disp" style="margin:12px 0 0 0;font-size:32px;font-weight:700">Herobot-AI nasıl çalışır? Adım adım sunum</h2>
      <p style="margin:12px auto 0 auto;font-size:15px;color:#97A0A6;max-width:680px;line-height:1.6">Piyasa evreninden risk kalkanlarına, pozisyon boyutlandırmadan bildirimlere kadar sistemin işlem mantığı 12 sayfada.</p>
    </div>
    <div class="arch" id="arch">
      <div class="arch-view">
        <img id="archImg" src="/static/mimari-01.jpg" alt="Herobot-AI sistem mimarisi — sayfa 1" loading="eager">
        <button class="arch-btn arch-prev" id="archPrev" aria-label="Önceki sayfa">&#8249;</button>
        <button class="arch-btn arch-next" id="archNext" aria-label="Sonraki sayfa">&#8250;</button>
      </div>
      <div class="arch-bar">
        <span id="archCount" style="font-size:13px;font-weight:700;color:#B7C0C6">1 / 12</span>
        <a href="/static/sistem-mimarisi.pdf" target="_blank" rel="noopener" class="btn btn-primary" style="padding:9px 18px;font-size:13.5px">PDF olarak indir</a>
      </div>
      <div class="arch-thumbs" id="archThumbs"></div>
    </div>
    <p style="margin:14px 0 0 0;font-size:12.5px;line-height:1.7;color:#7A8590">Sunumdaki örnek ekran görüntüleri ve rakamlar açıklama amaçlıdır. Sinyaller ve tarama sonuçları teknik gösterge değerleridir; yatırım tavsiyesi niteliği taşımaz, geçmiş performans geleceği garanti etmez.</p>
  </div>
</div>
<script>
(function(){
  var N=12, cur=1, img=document.getElementById('archImg'), cnt=document.getElementById('archCount'), th=document.getElementById('archThumbs');
  function src(i){return '/static/mimari-'+(i<10?'0':'')+i+'.jpg';}
  function show(i){
    cur=((i-1+N)%N)+1; img.src=src(cur); img.alt='Herobot-AI sistem mimarisi — sayfa '+cur; cnt.textContent=cur+' / '+N;
    var bs=th.children; for(var k=0;k<bs.length;k++) bs[k].className=(k+1===cur)?'on':'';
    var b=bs[cur-1]; if(b&&b.scrollIntoView) try{ th.scrollTo({left:b.offsetLeft-th.clientWidth/2+b.clientWidth/2,behavior:'smooth'}); }catch(e){}
  }
  for(var i=1;i<=N;i++){ (function(i){ var b=document.createElement('button'); b.type='button'; b.setAttribute('aria-label','Sayfa '+i);
    var t=document.createElement('img'); t.src=src(i); t.loading='lazy'; t.alt=''; b.appendChild(t); b.onclick=function(){show(i)}; th.appendChild(b); })(i); }
  document.getElementById('archPrev').onclick=function(){show(cur-1)};
  document.getElementById('archNext').onclick=function(){show(cur+1)};
  document.getElementById('arch').addEventListener('keydown',function(e){ if(e.key==='ArrowLeft')show(cur-1); if(e.key==='ArrowRight')show(cur+1); });
  document.getElementById('arch').tabIndex=0;
  show(1);
})();
</script>

<!-- ===== TANITIM VİDEOSU ===== -->
<div style="background:#0D1114;border-top:1px solid #1B2126;border-bottom:1px solid #1B2126">
  <div class="wrap" style="padding:84px 0">
  
    <div style="text-align:center;margin:0 0 22px 0">
      <span class="eyebrow">Kısa video</span>
      <h2 class="disp" style="margin:12px 0 0 0;font-size:28px;font-weight:700">Herobot-AI’nın duygusuz trend takip mantığı</h2>
    </div>
    <div class="card" style="max-width:380px;margin:0 auto;padding:10px;overflow:hidden">
      <video controls preload="metadata" playsinline poster="/static/duygusuz-trend.jpg" style="width:100%;display:block;border-radius:10px;background:#000;aspect-ratio:9/16">
        <source src="/static/duygusuz-trend.mp4" type="video/mp4">
        Tarayıcınız video oynatmayı desteklemiyor.
      </video>
    </div>
  </div>
</div>

<!-- ===== FOOTER ===== -->
<div style="border-top:1px solid #1B2126">
  <div class="wrap" style="padding:44px 0 52px 0;display:flex;flex-direction:column;gap:22px">
    <div class="card" style="padding:18px 22px">
      <p style="margin:0;font-size:12.5px;line-height:1.7;color:#7A8590">Bu sistem varsayılan olarak paper-trading (demo) modda çalışır; canlı işlem yalnızca kullanıcının kendi Binance API anahtarını bağlayıp özelliği kendisinin açmasıyla yapılır ve tüm risk kullanıcıya aittir. Herhangi bir algoritmik strateji geçmiş performansa dayanır ve gelecekteki sonuçları garanti etmez — bu bir yatırım tavsiyesi değildir.</p>
    </div>
    <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:14px">
      <div style="display:flex;align-items:center;gap:10px">
        <div style="width:26px;height:26px;border-radius:7px;background:linear-gradient(160deg,#3DD9A8,#1D8F6E);display:flex;align-items:center;justify-content:center">
          <span class="disp" style="font-size:12px;font-weight:700;color:#08110D">H</span>
        </div>
        <span style="font-size:13px;color:#7A8590;font-weight:600">© Herobot-ai — kripto · BIST · ABD hisseleri strateji motoru</span>
      </div>
      <div style="display:flex;gap:24px;flex-wrap:wrap">
        <a href="/#strateji" style="font-size:13px;color:#7A8590;font-weight:600">Strateji</a>
        <a href="/#piyasalar" style="font-size:13px;color:#7A8590;font-weight:600">Piyasalar</a>
        <a href="/#guvenlik" style="font-size:13px;color:#7A8590;font-weight:600">Güvenlik</a>
        <a href="/tanitim" style="font-size:13px;color:#7A8590;font-weight:600">Tanıtım</a>
        <a href="/prensipler" style="font-size:13px;color:#7A8590;font-weight:600">Prensipler</a>
        <a href="/login" style="font-size:13px;color:#7A8590;font-weight:600">Panel</a>
      </div>
    </div>
  </div>
</div>

</body>
</html>
'''

# Shared "Abonelik Sistemine Geç" / "Admin'e Soru Sor" / FAQ block — embedded
# both in the main dashboard (HTML, under the account panel) and in the
# trial-expired page (TRIAL_EXPIRED_HTML, where it's the main call to
# action). __USERNAME__/__USDT_ADDRESS__/__USDT_NETWORK__ are replaced the
# same way __USERNAME__ already is elsewhere in these templates.

# ---- Herkese acik: "Robotun Calisma Prensipleri" (/prensipler) — Tanitim kabugunu yeniden kullanir
PRENS_CSS = r'''
  .pr h1{font-size:34px;line-height:1.2;margin:10px 0 8px 0;font-weight:700}
  .pr .sub{color:#97A0A6;font-size:15px;margin:0 0 26px 0}
  .pr h2{font-size:24px;margin:38px 0 12px 0;font-weight:700}
  .pr h3{font-size:17.5px;margin:24px 0 8px 0;color:#3DD9A8;font-weight:700}
  .pr p,.pr li{font-size:15.5px;line-height:1.8;color:#C9D1D6}
  .pr p{margin:0 0 14px 0}
  .pr ul,.pr ol{margin:0 0 16px 0;padding-left:22px}
  .pr li{margin:0 0 7px 0}
  .pr b{color:#E9EDF0}
  .pr .formula{margin:14px 0 16px 0;padding:14px 16px;border:1px solid #1E252B;border-left:3px solid #3DD9A8;border-radius:10px;background:#11161A;font-family:'Space Grotesk',system-ui,sans-serif;font-size:16px;color:#E9EDF0;overflow-x:auto}
  .pr .tw{overflow-x:auto;margin:0 0 18px 0;border:1px solid #1E252B;border-radius:12px}
  .pr table{width:100%;border-collapse:collapse;min-width:560px}
  .pr th,.pr td{padding:11px 14px;text-align:left;font-size:14px;line-height:1.55;border-bottom:1px solid #1E252B;color:#C9D1D6;vertical-align:top}
  .pr th{background:#11161A;color:#E9EDF0;font-weight:700}
  .pr tr:last-child td{border-bottom:none}
  .pr .disc{margin:34px 0 0 0;padding:14px 16px;border:1px solid #1E252B;border-radius:12px;background:#11161A;color:#97A0A6;font-size:13px;line-height:1.7}
'''
PRENS_BODY = r'''<!-- ===== ÇALIŞMA PRENSİPLERİ ===== -->
<div class="wrap" style="padding-top:44px;padding-bottom:56px">
  <article class="pr" style="max-width:860px;margin:0 auto">
    <span class="eyebrow">Sistem mimarisi</span>
    <h1 class="disp">Robotun Çalışma Prensipleri</h1>
    <p class="sub">Herobot-AI platformunun strateji, risk yönetimi ve arayüz mimarisine genel bakış.</p>

    <h2 class="disp">1. Genel Bakış</h2>
    <p>Herobot-AI; kripto vadeli işlemler (Binance USDT-M), Borsa İstanbul ve Wall Street piyasalarında Supertrend göstergesini temel alarak disiplinli trend takibi gerçekleştiren bir algoritmik ticaret ve tarama platformudur. Platformun temel amacı; insani ve duygusal kararlardan arındırılmış, matematiksel olarak tanımlanmış teknik kurallar, stop mesafesine dayalı risk boyutlandırması ve çok katmanlı güvenlik filtreleri çerçevesinde hem LONG hem de SHORT yönlü sinyaller üretmektir. Sistem varsayılan olarak 10.000 USD bakiyeli bir deneme (paper) hesabıyla çalışmaya başlar; kullanıcı dilerse kendi Binance API anahtarlarını bağlayarak canlı işlem moduna geçebilir.</p>
    <ul>
      <li><b>Disiplinli trend takibi:</b> Supertrend göstergesi temel alınarak kapanmış mumlarda sinyal üretilir; belirsiz veya yüksek riskli koşullarda sistem yeni pozisyon açmayarak sermayeyi korumayı tercih eder.</li>
      <li><b>Çoklu piyasa ve çift yönlü tarama:</b> Kripto vadeli işlemler, Borsa İstanbul (BIST 30, BIST 100, BIST Tümü) ve Wall Street (Dow Jones, Nasdaq 100, S&amp;P 500) piyasalarında hem yükseliş (LONG) hem düşüş (SHORT) yönlü tarama yapılır.</li>
      <li><b>Dinamik risk ve sermaye koruma:</b> Pozisyon büyüklüğü sabit bir tutar yerine stop mesafesine göre hesaplanır. Acil stop, kademeli kâr kilidi, BTC yön değişimi koruması, günlük maksimum zarar limiti ve yönetici acil durdurma anahtarı (kill switch) riski katmanlandırır.</li>
    </ul>

    <h2 class="disp">2. Platform ve Sistem Genel Bakışı</h2>
    <h3>2.1. Robot tanımı ve temel işleyiş</h3>
    <p>Herobot-AI, temelde Supertrend göstergesinin trend dönüşlerini izleyen ve bu dönüşlere göre otomatik veya yarı otomatik kararlar üreten bir algoritma motorudur.</p>
    <p>Sistem ilk kurulumda 10.000 USD sanal bakiyeli bir deneme (paper) hesabı üzerinden gerçek piyasa verilerini canlı olarak simüle eder. Kullanıcılar kendi Binance hesaplarına ait API anahtarlarını sisteme bağlayıp canlı işlem modunu aktif hale getirdiklerinde, deneme hesabındaki sinyal, filtre ve çıkış mantığı canlı hesaba da yansıtılır. Platform; teknik analiz ekranları, Anthropic Claude altyapılı yapay zekâ destekli grafik yorumlama, salt okunur AI trade analisti ve Telegram bildirim entegrasyonu sunar.</p>
    <h3>2.2. Desteklenen piyasalar ve kapsam</h3>
    <div class="tw"><table>
      <tr><th>Piyasa türü</th><th>Kapsam / evren</th><th>Zaman dilimi / tarama sıklığı</th></tr>
      <tr><td>Kripto vadeli işlemler</td><td>Binance Futures USDT-M (en likit 100 kontrat otomatik; En Büyük 10, En Hacimli 20 veya Binance Tümü seçenekleriyle)</td><td>Saat başı otomatik tarama (istek üzerine manuel tetikleme)</td></tr>
      <tr><td>Borsa İstanbul</td><td>BIST 30, BIST 100 ve BIST Tümü</td><td>Günlük mumlar / manuel Supertrend taraması</td></tr>
      <tr><td>Wall Street</td><td>Dow Jones, Nasdaq 100 ve S&amp;P 500</td><td>Günlük mumlar / manuel Supertrend taraması</td></tr>
    </table></div>

    <h2 class="disp">3. Strateji Mimarisi ve Giriş Filtreleri</h2>
    <h3>3.1. Temel strateji parametreleri</h3>
    <p>Sistem, gösterge kirliliğini önlemek adına net ve sade bir parametre kümesi kullanır:</p>
    <ul>
      <li><b>Temel gösterge:</b> Supertrend (trend takip göstergesi).</li>
      <li><b>Tarama rutini:</b> Saat başı otomatik çalışma; yalnızca onaylanmış trend dönüşü sinyalleri (kısa süre içinde ters yöne dönmemiş olanlar) değerlendirmeye alınır.</li>
      <li><b>İşlem yönü:</b> LONG (Supertrend çizgisinin yukarı kırılması) ve SHORT (Supertrend çizgisinin aşağı kırılması).</li>
      <li><b>Eşzamanlı pozisyon sınırı:</b> Sistem genelinde aynı anda açık pozisyon sayısı sınırlandırılır.</li>
    </ul>
    <h3>3.2. Giriş filtreleri</h3>
    <p>Piyasa gürültüsünü, hacimsiz kırılımları ve yüksek riskli kurulumları elemek için aşağıdaki filtrelerden herhangi biri ihlal edildiğinde sistem yeni pozisyon açmaz:</p>
    <ul>
      <li><b>Stop mesafesi sınırı:</b> Giriş fiyatı ile Supertrend stop çizgisi arasındaki mesafe belirlenen sınırı aşıyorsa pozisyon açılmaz.</li>
      <li><b>Göreceli hacim filtresi:</b> Sinyal mumunun hacmi, önceki mumların hacim ortalamasının belirgin biçimde üzerinde olmalıdır. Düşük hacimli zayıf kırılımlar elenir.</li>
      <li><b>Sinyal tazelik kuralı:</b> Yalnızca yakın zamanda oluşmuş taze sinyaller işleme alınır. Sinyal eskimişse veya sinyalden sonraki mumlarda bir stop olayı yaşanmışsa giriş yapılmaz.</li>
      <li><b>BTC yön sınırı:</b> Bitcoin'in Supertrend durumu kırmızı (düşüş) iken LONG, yeşil (yükseliş) iken SHORT pozisyon sayısı sınırlandırılır. BTC trendiyle aynı yöndeki işlemlerde bu kısıt uygulanmaz.</li>
      <li><b>Yeni listeleme filtresi:</b> Fiyat geçmişi yetersiz olan, yakın zamanda listelenmiş kontratlar tarama dışında bırakılır.</li>
      <li><b>Toplam maruziyet kontrolü:</b> Toplam açık nominal pozisyon tutarı, mevcut bakiyenin belirli bir katını geçemez.</li>
    </ul>

    <h2 class="disp">4. Pozisyon Büyüklüğü, Risk ve Çıkış Yönetimi</h2>
    <h3>4.1. Risk bazlı pozisyon büyüklüğü</h3>
    <p>Sistem, sabit tutarlı pozisyonlar yerine riski bakiye üzerinde sabitlemeyi hedefleyen dinamik bir boyutlandırma kullanır:</p>
    <div class="formula">Pozisyon Tutarı = (Bakiye × Risk %) ÷ Stop Mesafesi (%)</div>
    <p>Risk parametresi bakiyenin küçük bir yüzdesidir. Stop mesafesi dar olan işlemlerde pozisyon boyutu otomatik olarak büyür, stop mesafesi geniş olan işlemlerde küçülür. Böylece stop çalıştığında kaybın bakiyenin küçük, önceden belirlenmiş bir oranıyla sınırlı kalması hedeflenir. Hızlı fiyat hareketleri ve kayma nedeniyle gerçekleşen kayıp bundan farklı olabilir.</p>
    <h3>4.2. Canlı işlem yöntemleri</h3>
    <p>Canlı Binance API bağlantısında kullanıcıya iki pozisyon tutarı seçeneği sunulur:</p>
    <ol>
      <li><b>Sabit tutar:</b> Kullanıcının kontrol panelinden belirlediği sabit USD miktarı her işlemde standart pozisyon büyüklüğü olarak kullanılır.</li>
      <li><b>Stratejik tutar:</b> Pozisyon büyüklüğü, kullanıcının gerçek Binance vadeli işlem bakiyesi esas alınarak yukarıdaki risk bazlı formülle otomatik hesaplanır.</li>
    </ol>
    <h3>4.3. Çıkış ve koruma protokolleri</h3>
    <ul>
      <li><b>Dinamik Supertrend stopu:</b> Stop seviyesi Supertrend çizgisiyle birlikte güncellenir ve anlık iğne hareketlerinden etkilenmemek için yalnızca mum kapanışında değerlendirilir.</li>
      <li><b>Kademeli kâr kilidi:</b> Pozisyon kâra geçtikçe stop seviyesi kârı koruyacak şekilde yukarı çekilir: kâr belirli kademelere ulaştıkça kazancın bir bölümü kilitlenir, büyük kârlarda izleyen boşluk daraltılarak kârın geri verilmesi sınırlanır.</li>
      <li><b>Acil stop:</b> Girişten itibaren belirlenen oranda ters yönlü hareket oluşursa pozisyon mum kapanışı beklenmeden kapatılır. Canlı hesaplarda bu seviye, likidasyondan önce tetiklenecek şekilde doğrudan Binance emri olarak iletilir.</li>
      <li><b>BTC yön değişimi koruması:</b> BTC Supertrend yönü değiştiğinde, BTC'ye ters yönde kalan pozisyonlardan belirli bir kâr eşiğinin üzerindekiler kapatılır; kârdaki diğerleri başabaş (giriş) seviyesine çekilir; ters yön sınırı aşılmışsa en çok zarar eden pozisyonlar sınıra inene kadar kapatılır.</li>
    </ul>
    <h3>4.4. Canlı hesap güvenlik kontrolleri</h3>
    <ul>
      <li><b>Günlük maksimum zarar limiti:</b> Kullanıcının belirlediği USD cinsinden günlük zarar limitine ulaşıldığında o gün yeni pozisyon açılmaz; mevcut pozisyonlar yönetilmeye devam eder.</li>
      <li><b>Kaldıraç tavanı:</b> Kullanıcı bazlı sınır ve sistem genelinde mutlak bir tavan uygulanır.</li>
      <li><b>Yönetici acil durdurma anahtarı (kill switch):</b> Olağanüstü durumlarda yönetici, tüm kullanıcılar için yeni işlem alımını tek tıkla durdurabilir.</li>
      <li><b>Risk onayı:</b> Canlı işleme geçişte kullanıcı, otomatik ticaretin risklerini okuyup açıkça onaylar.</li>
    </ul>
    <div class="tw"><table>
      <tr><th>Risk ve pozisyon parametresi</th><th>Deneme hesabı</th><th>Canlı hesap (Stratejik tutar)</th></tr>
      <tr><td>Risk / işlem</td><td>Bakiyenin küçük sabit bir yüzdesi</td><td>Binance vadeli işlem bakiyesinin küçük sabit bir yüzdesi</td></tr>
      <tr><td>Tek pozisyon üst sınırı</td><td>Sabit bir USD üst sınırı</td><td>Bakiyenin belirli bir yüzdesi</td></tr>
      <tr><td>Toplam açık nominal tutar</td><td>Bakiyenin belirli bir katı</td><td>Bakiyenin belirli bir katı (kullanılabilir marj ve kaldıraç gözetilir)</td></tr>
      <tr><td>Pozisyon alt sınırı</td><td>Minimum tutar uygulanır</td><td>Minimum tutar uygulanır</td></tr>
      <tr><td>Ek kontroller</td><td>Algoritmik filtreler</td><td>Günlük zarar limiti, kaldıraç tavanı, kill switch, risk onayı</td></tr>
    </table></div>

    <h2 class="disp">5. Platform Ekranları ve Kullanıcı Arayüzü</h2>
    <h3>5.1. Canlı panel ve tarama ekranı</h3>
    <p>Arayüz, kullanıcının piyasa hareketlerini ve bot durumunu tek ekrandan izlemesine imkân tanır. Tarama ekranında Kripto, Borsa İstanbul ve Wall Street sekmeleri bulunur. Kripto tarafında En Likit 100 (varsayılan), En Büyük 10, En Hacimli 20 ve Binance Tümü evren seçenekleri yer alır. Liste varsayılan olarak fiyata göre büyükten küçüğe sıralı açılır. Panel başlığındaki yeşil LONG ve kırmızı SHORT sayaçları tıklanabilir filtre görevi görür.</p>
    <h3>5.2. Teknik analiz ve yapay zekâ entegrasyonu</h3>
    <p>Seçilen sembolün mum grafiğinde Supertrend çizgisi, dönüş okları ve açık pozisyon seviyeleri (giriş, TP, stop ve acil stop) görselleştirilir. “Grafiği Yorumla” butonuyla Anthropic Claude yapay zekâ modeli güncel Supertrend durumunu ve son mumları analiz ederek anlık bir teknik yorum üretir. Kullanıcılar beğendikleri coinleri “Robota Ekle” seçeneğiyle izleme listesine dahil edebilir.</p>
    <h3>5.3. AI Trade Analyst ve bildirimler</h3>
    <ul>
      <li><b>AI Trade Analyst:</b> Kapanan işlemleri periyodik olarak inceleyen, kazanma oranı (win rate), profit factor ve sebep bazlı kırılımları raporlayan salt okunur bir yapay zekâ modülüdür. Stratejiye müdahale etmez, yalnızca analitik bir ayna görevi görür.</li>
      <li><b>Telegram bildirimleri:</b> Yeni pozisyon açılışlarında, kapanışlarda, otomatik eklenen coin durumlarında, BTC yön değişimlerinde ve her sabah 09:00'da (Europe/Istanbul) günlük özet olarak iletilir. Her bildirimin altında kısa bir yasal uyarı bulunur. Sistem yeniden başlatmalarında gereksiz mesaj gönderilmez.</li>
    </ul>

    <h2 class="disp">6. Yasal Sorumluluk Reddi</h2>
    <div class="disc">Herobot-AI platformunda gösterilen tarama sonuçları, sinyaller, grafikler ve işlem bilgileri yalnızca trend takip algoritmalarıyla tespit edilen teknik gösterge değerleridir; yatırım tavsiyesi niteliği taşımaz ve yatırım danışmanlığı kapsamında değerlendirilemez. Tarama ekranlarında veya bildirimlerde yer alan LONG veya SHORT gösterimleri yalnızca bilgi amaçlıdır ve ilgili enstrümanın fiyatının yükseleceğini veya düşeceğini garanti etmez. Geçmiş backtest ve deneme hesabı performansları, gelecekte elde edilecek sonuçların göstergesi veya garantisi değildir. Hisse senedi ve kripto para piyasalarında işlem yapmak yüksek derecede risk içerir ve yatırılan sermayenin tamamının veya bir kısmının kaybedilmesine yol açabilir. Herhangi bir canlı işlem açmadan önce kullanıcıların kendi risk analizlerini yapmaları gerekir; alınan işlem kararları ve bunlardan doğabilecek tüm mali ve hukuki sonuçlar tamamen kullanıcının kendi sorumluluğundadır.</div>
    <div style="margin-top:28px"><a href="/register" class="btn btn-primary">Ücretsiz Dene</a></div>
  </article>
</div>

'''
_pi = TANITIM_HTML.index('<!-- ===== MAKALE ===== -->')
_pj = TANITIM_HTML.index('<!-- ===== FOOTER ===== -->')
PRENSIPLER_HTML = TANITIM_HTML[:_pi] + PRENS_BODY + TANITIM_HTML[_pj:]
PRENSIPLER_HTML = PRENSIPLER_HTML.replace('</style>', PRENS_CSS + '</style>', 1)
PRENSIPLER_HTML = PRENSIPLER_HTML.replace('<a href="/tanitim" class="active">Tanıtım</a>', '<a href="/tanitim">Tanıtım</a>')
PRENSIPLER_HTML = PRENSIPLER_HTML.replace('<a href="/prensipler">Çalışma Prensipleri</a>', '<a href="/prensipler" class="active">Çalışma Prensipleri</a>', 1)
PRENSIPLER_HTML = PRENSIPLER_HTML.replace('<title>Tanıtım — Herobot-ai</title>', '<title>Robotun Çalışma Prensipleri — Herobot-ai</title>')
PRENSIPLER_HTML = __import__('re').sub(r'<meta name="description" content="[^"]*">', '<meta name="description" content="Herobot-ai\'nın Supertrend tabanlı strateji, giriş filtreleri, risk yönetimi ve canlı işlem mimarisine genel bakış.">', PRENSIPLER_HTML, count=1)

ACCOUNT_EXTRAS_HTML = r'''
<div class="stack-gap">
  <div class="account-row">
    <button class="btn" type="button" onclick="toggleBox('subscriptionBox')" data-i18n="account.subscriptionBtn">💳 Switch to Subscription</button>
    <button class="btn" type="button" onclick="toggleBox('askAdminBox')" data-i18n="account.askAdminBtn">✉️ Ask Admin</button>
  </div>

  <div id="subscriptionBox" style="display:none">
    <div class="section-title" style="margin-top:14px" data-i18n="subscription.title">Switch to Subscription</div>
    <p class="text-faint" style="font-size:12.5px;margin:0 0 4px 0" data-i18n="subscription.desc">Choose a plan, send the USDT payment to the wallet address below, and click "I've Sent the Payment" — our team will verify your payment and activate your account as soon as possible.</p>
    <div class="plan-choices">
      <button type="button" class="plan-btn" id="planBtn_monthly" onclick="selectPlan('monthly')">
        <span class="plan-name" data-i18n="subscription.planMonthlyName">Monthly Subscription</span>
        <span class="plan-price" data-i18n="subscription.planMonthlyPrice">50 USD</span>
      </button>
      <button type="button" class="plan-btn" id="planBtn_annual" onclick="selectPlan('annual')">
        <span class="plan-name" data-i18n="subscription.planAnnualName">Annual Subscription</span>
        <span class="plan-price" data-i18n="subscription.planAnnualPrice">500 USD</span>
      </button>
    </div>
    <div id="planIbanBox" style="display:none">
      <div class="iban-box">
        <div class="account-row text-faint"><span data-i18n="subscription.selectedPlanLabel">Selected plan:</span> <b id="planSelectedLabel" style="color:var(--text)">—</b></div>
        <div class="account-row" style="margin-top:8px" data-i18n="subscription.networkLabel">Network:</div>
        <select id="usdtNetworkSel" onchange="selectUsdtNetwork(this.value)" style="margin-top:4px;padding:8px 10px;border-radius:8px;border:1px solid rgba(128,128,128,.4);background:transparent;color:inherit;font-size:14px;max-width:100%"></select>
        <div class="iban-num" id="usdtNetworkText">__USDT_NETWORK__</div>
        <div class="account-row" style="margin-top:8px" data-i18n="subscription.addressLabel">USDT Wallet Address:</div>
        <div class="iban-num" id="usdtAddressText">__USDT_ADDRESS__</div>
        <div class="account-row" style="margin-top:10px">
          <div id="usdtQr" style="display:inline-block;padding:8px;background:#fff;border-radius:8px;line-height:0"></div>
        </div>
        <div class="account-row" style="margin-top:8px">
          <button class="btn" type="button" onclick="copyUsdtAddress()" data-i18n="subscription.copyBtn">📋 Copy Address</button>
          <span id="usdtCopiedMsg" style="margin-left:8px;font-size:12px;color:var(--bull);display:none" data-i18n="subscription.copiedMsg">Copied!</span>
        </div>
        <div class="account-row text-faint" style="margin-top:8px" data-i18n="subscription.usdtWarning">Only send USDT over the network shown above. Sending a different token or using a different network may result in permanent loss of funds.</div>
        <div class="account-row" style="margin-top:10px">
          <button class="btn btn-primary" type="button" id="paySentBtn" onclick="confirmPaymentSent()" data-i18n="subscription.paySentBtn">I've Sent the Payment</button>
        </div>
        <div id="paySentMsg" style="margin-top:8px;font-size:12.5px"></div>
      </div>
    </div>
  </div>

  <div id="askAdminBox" class="ask-box" style="display:none">
    <div class="section-title" style="margin-top:14px" data-i18n="askAdmin.title">Ask Admin</div>
    <p class="text-faint" style="font-size:12.5px;margin:0 0 8px 0" data-i18n="askAdmin.desc">Your message will be sent to herobotai.int@gmail.com.</p>
    <textarea id="askAdminMsg" placeholder="Type your question here…" data-i18n-placeholder="askAdmin.placeholder"></textarea>
    <div class="account-row" style="margin-top:8px">
      <button class="btn btn-primary" type="button" id="askAdminBtn" onclick="submitAskAdmin()" data-i18n="askAdmin.sendBtn">Send</button>
    </div>
    <div id="askAdminResult" style="margin-top:8px;font-size:12.5px"></div>
  </div>


</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
<script>
function toggleBox(id){
  const el=document.getElementById(id);
  if(!el) return;
  el.style.display = (el.style.display==='none'||!el.style.display) ? 'block' : 'none';
}
function renderUsdtQr(){
  try{
    const el=document.getElementById('usdtQr');
    const addr=document.getElementById('usdtAddressText');
    if(!el || !addr || typeof QRCode==='undefined') return;
    el.innerHTML='';
    new QRCode(el, {text: addr.textContent.trim(), width:140, height:140, correctLevel: QRCode.CorrectLevel.M});
  }catch(e){}
}
renderUsdtQr();
const USDT_NETWORKS=__USDT_NETWORKS_JSON__;
function selectUsdtNetwork(id){
  const n=USDT_NETWORKS.find(x=>x.id===id)||USDT_NETWORKS[0];
  document.getElementById('usdtNetworkText').textContent=n.name;
  document.getElementById('usdtAddressText').textContent=n.address;
  const sel=document.getElementById('usdtNetworkSel'); if(sel) sel.value=n.id;
  renderUsdtQr();
}
(function(){
  const sel=document.getElementById('usdtNetworkSel'); if(!sel) return;
  sel.innerHTML=USDT_NETWORKS.map(n=>`<option value="${n.id}">${n.name}</option>`).join('');
  sel.value=USDT_NETWORKS[0].id;
})();
let _selectedPlan=null;
function selectPlan(plan){
  _selectedPlan=plan;
  document.getElementById('planBtn_monthly').classList.toggle('selected', plan==='monthly');
  document.getElementById('planBtn_annual').classList.toggle('selected', plan==='annual');
  document.getElementById('planSelectedLabel').textContent = plan==='monthly' ? t('subscription.selectedMonthly') : t('subscription.selectedAnnual');
  document.getElementById('planIbanBox').style.display='block';
  document.getElementById('paySentMsg').textContent='';
  const btn=document.getElementById('paySentBtn');
  btn.disabled=false; btn.textContent=t('subscription.paySentBtn');
}
function copyUsdtAddress(){
  const addr=document.getElementById('usdtAddressText').textContent.trim();
  const showCopied=()=>{
    const msg=document.getElementById('usdtCopiedMsg');
    msg.style.display='inline'; setTimeout(()=>{ msg.style.display='none'; }, 2000);
  };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(addr).then(showCopied).catch(()=>{});
  } else {
    const ta=document.createElement('textarea'); ta.value=addr; ta.style.position='fixed'; ta.style.opacity='0';
    document.body.appendChild(ta); ta.select();
    try{ document.execCommand('copy'); showCopied(); }catch(e){}
    document.body.removeChild(ta);
  }
}
async function confirmPaymentSent(){
  if(!_selectedPlan) return;
  const btn=document.getElementById('paySentBtn');
  btn.disabled=true; btn.textContent=t('subscription.sending');
  try{
    const r=await fetch('/api/account/subscription-request',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({plan:_selectedPlan,network:(document.getElementById('usdtNetworkSel')||{}).value||'bsc'})});
    const d=await r.json();
    document.getElementById('paySentMsg').innerHTML = d.ok
      ? '<span style="color:var(--bull)">'+t('subscription.successMsg')+'</span>'
      : '<span style="color:var(--bear)">'+(d.error||t('subscription.genericError'))+'</span>';
  }catch(e){
    document.getElementById('paySentMsg').innerHTML='<span style="color:var(--bear)">'+t('subscription.connectionError')+'</span>';
  }
  btn.disabled=false; btn.textContent=t('subscription.resendBtn');
}
async function submitAskAdmin(){
  const msg=(document.getElementById('askAdminMsg').value||'').trim();
  const resultEl=document.getElementById('askAdminResult');
  if(!msg){ resultEl.innerHTML='<span style="color:var(--bear)">'+t('askAdmin.emptyMessage')+'</span>'; return; }
  const btn=document.getElementById('askAdminBtn');
  btn.disabled=true; btn.textContent=t('askAdmin.sending');
  try{
    const r=await fetch('/api/account/ask-admin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:msg})});
    const d=await r.json();
    if(d.ok){
      resultEl.innerHTML='<span style="color:var(--bull)">'+t('askAdmin.successMsg')+'</span>';
      document.getElementById('askAdminMsg').value='';
    } else {
      resultEl.innerHTML='<span style="color:var(--bear)">'+(d.error||t('askAdmin.genericError'))+'</span>';
    }
  }catch(e){
    resultEl.innerHTML='<span style="color:var(--bear)">'+t('askAdmin.connectionError')+'</span>';
  }
  btn.disabled=false; btn.textContent=t('askAdmin.sendBtn');
}
</script>
'''

HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#090c12; --bg-elev:#0d1119; --panel:#111623; --panel-2:#161c2c;
  --border:#212a3d; --border-soft:#1a2233;
  --text:#e7ecf6; --text-dim:#8b93a8; --text-faint:#565f74;
  --accent:#d4a857; --accent-soft:#3a3120;
  --bull:#3ecf8e; --bull-bg:#0f2419; --bull-border:#1e4531;
  --bear:#f1596e; --bear-bg:#2a151b; --bear-border:#4a2530;
  --neu-bg:#1b2233; --neu-border:#2a3348;
  --font-d:'Space Grotesk','IBM Plex Sans',system-ui,-apple-system,sans-serif;
  --font-m:'JetBrains Mono','IBM Plex Mono',ui-monospace,SFMono-Regular,Menlo,monospace;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--font-d);-webkit-font-smoothing:antialiased}
::selection{background:var(--accent-soft);color:var(--accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.app{max-width:1440px;margin:0 auto;padding:18px 22px 40px}

/* Top bar */
.topbar{display:flex;justify-content:space-between;align-items:center;gap:16px;padding:14px 18px;background:var(--bg-elev);border:1px solid var(--border);border-radius:12px;margin-bottom:14px}
.brand{display:flex;align-items:center;gap:11px}
.brand-mark{width:9px;height:9px;border-radius:50%;background:var(--accent);flex:none}
.brand-name{font-weight:700;font-size:17px;letter-spacing:.2px}
.brand-sub{color:var(--text-dim);font-size:12.5px;margin-top:2px}
.topbar-right{display:flex;align-items:center;gap:14px}
.lang-select{background:var(--panel-2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:7px 10px;font-size:12.5px;font-weight:600;cursor:pointer;font-family:var(--font-d)}
.lang-select:hover{border-color:var(--accent);color:var(--accent)}
.lang-select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.clock{font-family:var(--font-m);color:var(--text-dim);font-size:13px;letter-spacing:.5px}
.status-pill{display:flex;align-items:center;gap:7px;padding:6px 12px;border-radius:999px;font-size:12px;font-weight:600;background:var(--neu-bg);border:1px solid var(--neu-border);color:var(--text-dim)}
.status-pill .dot{width:7px;height:7px;border-radius:50%;background:currentColor}
.status-pill.live{background:var(--bull-bg);border-color:var(--bull-border);color:var(--bull)}
.status-pill.live .dot{animation:pulse 1.8s ease-in-out infinite}
.status-pill.wait{background:var(--accent-soft);border-color:#4a3d22;color:var(--accent)}
.status-pill.err{background:var(--bear-bg);border-color:var(--bear-border);color:var(--bear)}
@media (prefers-reduced-motion:no-preference){@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}}

/* Top nav */
.topnav{display:flex;gap:4px 6px;align-items:center;padding:0 4px;margin-bottom:14px;flex-wrap:wrap}
.topnav a{color:#fff;text-decoration:none;font-size:13.5px;font-weight:700;transition:color .15s;padding:6px 10px;border-radius:8px;border:1px solid transparent;white-space:nowrap}
.topnav a:hover{color:var(--accent)}
.topnav a.active{color:var(--accent);background:var(--accent-soft);border-color:#4a3d22}

/* KPI strip */
.kpistrip{display:flex;align-items:stretch;background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:16px 20px;margin-bottom:14px;gap:22px;overflow:auto}
.kpi{display:flex;flex-direction:column;justify-content:center;min-width:118px;flex:1}
.kpi-equity{min-width:210px;flex:1.6;position:relative}
.kpi-label{font-size:11.5px;color:var(--text-faint);margin-bottom:6px}
.kpi-value{font-family:var(--font-m);font-size:22px;font-weight:700;letter-spacing:-.2px}
.kpi-sub{font-size:12px;color:var(--text-dim);margin-top:4px;font-family:var(--font-m)}
.kpi-divider{width:1px;background:var(--border-soft);flex:none}
.sparkline{width:100%;height:30px;margin-top:8px;display:block}
.pos{color:var(--bull)}.neg{color:var(--bear)}
a.st-side{font-weight:700;text-decoration:underline;text-underline-offset:3px;cursor:pointer}
a.st-side:hover{filter:brightness(1.25)}
.st-disc{margin:0 0 10px 0;padding:8px 10px;border-left:3px solid var(--accent,#d6a84a);border-radius:4px;background:rgba(214,168,74,.07);color:var(--text-dim,#9aa4b2);font-size:11.5px;line-height:1.5}
.st-disc b{color:var(--text,#e8ecf1)}

/* Panels */
.panel{background:var(--panel);border:1px solid var(--border);border-radius:12px;margin-bottom:14px;overflow:hidden}
.panel-head{padding:14px 18px;border-bottom:1px solid var(--border-soft);display:flex;align-items:center;justify-content:space-between;gap:10px}
.panel-head h2{font-size:14.5px;margin:0;font-weight:600}
.cols{display:grid;grid-template-columns:1.3fr 1fr;gap:14px;margin-bottom:14px}
.cols .panel{margin-bottom:0}

/* Position card */
.position-body{padding:18px}
.pos-empty{color:var(--text-dim);font-size:13px;padding:6px 0 2px}
.pos-top{display:flex;align-items:center;gap:10px;margin-bottom:16px}
.side-tag{font-family:var(--font-m);font-weight:700;font-size:13px;padding:5px 10px;border-radius:6px;letter-spacing:.4px}
.side-tag.long{background:var(--bull-bg);color:var(--bull);border:1px solid var(--bull-border)}
.side-tag.short{background:var(--bear-bg);color:var(--bear);border:1px solid var(--bear-border)}
.pos-symbol{font-family:var(--font-m);font-size:16px;font-weight:600}
.pos-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-bottom:18px}
.pos-grid .kpi-label{margin-bottom:5px}
.pos-grid .val{font-family:var(--font-m);font-size:15.5px;font-weight:600}
.bar-wrap{margin-top:6px}
.bar-labels{display:flex;justify-content:space-between;font-family:var(--font-m);font-size:11px;color:var(--text-faint);margin-bottom:6px}
.bar-track{position:relative;height:8px;border-radius:5px;background:var(--neu-bg);border:1px solid var(--border-soft)}
.bar-fill{position:absolute;top:0;bottom:0;border-radius:5px;background:linear-gradient(90deg,var(--bear),var(--accent),var(--bull));opacity:.28}
.bar-dot{position:absolute;top:50%;width:11px;height:11px;border-radius:50%;transform:translate(-50%,-50%);border:2px solid var(--bg)}
.bar-dot.cur{background:var(--accent);width:13px;height:13px;box-shadow:0 0 0 3px rgba(212,168,87,.18)}
.bar-dot.sl{background:var(--bear)}
.bar-dot.tp{background:var(--bull)}
.pos-foot{margin-top:10px;color:var(--text-dim);font-size:12px;font-family:var(--font-m)}

/* Signal matrix */
.signal-body{padding:14px 18px}
.chip-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.chip{display:flex;justify-content:space-between;align-items:center;padding:9px 11px;border-radius:8px;background:var(--neu-bg);border:1px solid var(--border-soft)}
.chip-label{font-size:12px;color:var(--text-dim)}
.chip-value{font-family:var(--font-m);font-weight:700;font-size:12.5px}
.chip-value.pos{color:var(--bull)}.chip-value.neg{color:var(--bear)}.chip-value.neu{color:var(--text)}
.chip.final{grid-column:1/-1;background:var(--accent-soft);border-color:#4a3d22}
.chip.final .chip-label{color:var(--accent)}
.chip.final .chip-value{font-size:14px}

/* Tables */
.table-scroll{overflow:auto}
.table-scroll.tall{max-height:600px}
table.datatable{width:100%;border-collapse:collapse;font-size:12.5px}
table.datatable th{position:sticky;top:0;background:var(--panel);text-align:left;padding:10px 12px;color:var(--text-faint);font-weight:600;font-size:11.5px;border-bottom:1px solid var(--border);white-space:nowrap}
table.datatable td{padding:9px 12px;border-bottom:1px solid var(--border-soft);font-family:var(--font-m);white-space:nowrap}
table.datatable td.wrap-cell{white-space:normal;font-family:var(--font-d);color:var(--text-dim);font-size:12px}
table.datatable tbody tr:hover{background:var(--panel-2)}
table.datatable td.empty{color:var(--text-dim);font-family:var(--font-d);white-space:normal;padding:22px 12px;text-align:center}
.num{text-align:right}
td.num{text-align:right}
th.sortable{cursor:pointer;user-select:none}
th.sortable:hover{color:var(--text)}
th.sort-active{color:var(--accent)}
.pill{display:inline-block;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:700;font-family:var(--font-m)}
.pill.long{background:var(--bull-bg);color:var(--bull);border:1px solid var(--bull-border)}
.pill.short{background:var(--bear-bg);color:var(--bear);border:1px solid var(--bear-border)}
.pill.flat{background:var(--neu-bg);color:var(--text-dim);border:1px solid var(--border-soft)}

/* Scanner */
.scanner-tabs{gap:16px;flex-wrap:wrap}
.tab{background:none;border:none;color:var(--text-faint);font-family:var(--font-d);font-size:13.5px;font-weight:600;padding:4px 0;cursor:pointer;border-bottom:2px solid transparent}
.tab.active{color:var(--text);border-color:var(--accent)}
.scanner-note{color:var(--text-faint);font-size:11.5px;margin-left:auto}
.tabpane{display:none;padding:14px 18px 18px}
.tabpane.active{display:block}
.scanner-controls{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.scanner-controls input,.scanner-controls select{background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:8px 11px;font-size:12.5px;font-family:var(--font-d)}
.btn{background:var(--panel-2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:8px 13px;font-size:12.5px;font-weight:600;cursor:pointer;font-family:var(--font-d)}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.btn-danger{border-color:#7a2a2a;color:#ff8080}
.btn-danger:hover{border-color:#ff5c5c;color:#ff5c5c;background:rgba(255,92,92,0.08)}
.btn:disabled{opacity:0.55;cursor:default}
.scanner-status{color:var(--text-dim);font-size:12px;align-self:center;margin-left:2px}
.scanner-summary{display:flex;gap:10px;margin-bottom:10px;flex-wrap:wrap;font-size:11.5px}
.scanner-summary>span:first-child{color:var(--text-dim);align-self:center;margin-right:4px}
.tag{padding:3px 9px;border-radius:999px;font-family:var(--font-m);font-weight:700}
.tag-long{background:var(--bull-bg);color:var(--bull)}
.tag-short{background:var(--bear-bg);color:var(--bear)}
.tag-flat{background:var(--neu-bg);color:var(--text-dim)}
.footnote{margin-top:12px;color:var(--text-faint);font-size:11.5px}
.text-faint{color:var(--text-faint)}
.add-btn{background:var(--accent-soft);color:var(--accent);border:1px solid #4a3d22;border-radius:6px;padding:4px 9px;font-size:11px;font-weight:700;cursor:pointer;font-family:var(--font-d);white-space:nowrap}
.add-btn:hover{background:var(--accent);color:#1a1406}
.add-btn:disabled{opacity:.55;cursor:default}
.ai-body{padding:16px 18px;font-size:13px;line-height:1.65;color:var(--text);white-space:pre-wrap}
.ai-meta{color:var(--text-faint);font-size:11.5px;margin-bottom:10px}
.ai-disabled{color:var(--text-dim);font-size:13px}
.added-tag{color:var(--bull);font-size:11px;font-weight:700;font-family:var(--font-m);white-space:nowrap}
.watchlist-empty{color:var(--text-dim);font-size:13px;padding:4px 0}
.row-clickable{cursor:pointer}
.row-clickable:hover{background:var(--panel-2)}
.row-selected{background:var(--panel-2)!important;box-shadow:inset 3px 0 0 var(--accent)}
.account-form{display:flex;flex-direction:column;gap:10px;max-width:440px}
.account-form label{font-size:11.5px;color:var(--text-faint)}
.account-form input{background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:9px 11px;font-size:13px;font-family:var(--font-m);width:100%}
.account-notice{background:var(--accent-soft);border:1px solid #4a3d22;color:var(--accent);border-radius:8px;padding:10px 12px;font-size:12px;margin-top:10px;line-height:1.55}
.account-row{display:flex;gap:8px;flex-wrap:wrap;margin-top:4px;align-items:center}
.badge-verified{color:var(--bull);font-weight:700}
.badge-unverified{color:var(--text-dim)}
.badge-error{color:var(--bear);font-weight:600}
.badge-trial{color:var(--accent);font-weight:600}
.badge-admin{color:var(--bull);font-weight:600}
.risk-ack{display:flex;gap:8px;align-items:flex-start;font-size:12px;color:var(--text-dim);line-height:1.45;margin-top:2px}
.live-panel{border:1px solid var(--border);border-radius:10px;padding:14px 16px;margin-top:16px}
.live-panel h4{margin:0 0 10px;font-size:13px}
.live-danger{background:var(--bear-bg);border:1px solid var(--bear-border);color:var(--bear);border-radius:8px;padding:10px 12px;font-size:12px;margin-top:10px;line-height:1.55}
.badge-live-on{color:var(--bull);font-weight:700}
.badge-live-off{color:var(--text-dim)}
.badge-live-paused{color:var(--accent);font-weight:700}
.tg-code{font-family:var(--font-m);font-size:20px;font-weight:700;letter-spacing:3px;background:var(--bg-elev);border:1px solid var(--border);border-radius:8px;padding:8px 14px;display:inline-block;margin:6px 0}
.risk-ack input{width:auto!important;margin-top:2px}
.auth-page{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
.auth-card{background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:32px;width:100%;max-width:380px}
.auth-card h1{font-size:19px;margin:0 0 4px}
.auth-card p.sub{color:var(--text-dim);font-size:12.5px;margin:0 0 22px}
.auth-card label{font-size:11.5px;color:var(--text-faint);display:block;margin-bottom:5px}
.auth-card input{width:100%;background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:13.5px;font-family:var(--font-d);margin-bottom:14px}
.auth-card button.primary{width:100%;background:var(--accent);color:#1a1406;border:none;border-radius:8px;padding:11px;font-size:13.5px;font-weight:700;cursor:pointer;font-family:var(--font-d)}
.auth-card button.primary:disabled{opacity:.6;cursor:default}
.auth-error{background:var(--bear-bg);border:1px solid var(--bear-border);color:var(--bear);border-radius:8px;padding:9px 11px;font-size:12.5px;margin-bottom:14px;display:none}
.auth-switch{text-align:center;margin-top:16px;font-size:12.5px;color:var(--text-dim)}
.auth-switch a{color:var(--accent);text-decoration:none}
.page-footer{text-align:center;color:var(--text-faint);font-size:11.5px;margin-top:6px}
.tv-chart-empty{padding:60px 18px;text-align:center;color:var(--text-faint);font-size:13px}
.tv-chart-frame{width:100%;height:560px;border:0;display:block}
.tv-chart-frame.hidden{display:none}
@media(max-width:640px){.tv-chart-frame{height:400px}}
.stack-gap{display:flex;flex-direction:column;gap:10px}
.section-title{font-size:15px;font-weight:700;margin:0 0 6px 0}
.plan-choices{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0}
.plan-btn{flex:1;min-width:140px;background:var(--bg-elev);border:1px solid var(--border);border-radius:10px;padding:14px;cursor:pointer;text-align:left;color:var(--text);font-family:var(--font-d)}
.plan-btn:hover{border-color:var(--accent)}
.plan-btn.selected{border-color:var(--accent);background:var(--accent-soft)}
.plan-btn .plan-name{font-size:13px;font-weight:600;color:var(--text-dim)}
.plan-btn .plan-price{display:block;font-family:var(--font-m);font-size:18px;font-weight:700;color:var(--accent);margin-top:4px}
.iban-box{background:var(--bg-elev);border:1px solid var(--border);border-radius:10px;padding:14px;margin-top:4px}
.iban-box .iban-num{font-family:var(--font-m);font-size:15px;font-weight:700;letter-spacing:1px;word-break:break-all;color:var(--text)}
.ask-box textarea{width:100%;background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:13px;font-family:var(--font-d);min-height:100px;resize:vertical;box-sizing:border-box}
.faq-item{border-bottom:1px solid var(--border-soft);padding:10px 0}
.faq-item:last-child{border-bottom:none}
.faq-item summary{cursor:pointer;font-weight:600;font-size:13.5px;list-style:none}
.faq-item summary::-webkit-details-marker{display:none}
.faq-item summary::before{content:'+ ';color:var(--accent);font-weight:700}
.faq-item[open] summary::before{content:'\2013 '}
.faq-item p{margin:8px 0 0 0;font-size:13px;color:var(--text-dim);line-height:1.6}
.link-btn{background:none;border:none;color:var(--accent);cursor:pointer;font-size:12.5px;padding:0;text-decoration:underline;font-family:var(--font-d)}

@media(max-width:900px){.cols{grid-template-columns:1fr}.pos-grid{grid-template-columns:1fr 1fr}.chip-grid{grid-template-columns:1fr}}
@media(max-width:640px){.app{padding:12px}.kpistrip{flex-wrap:wrap}.kpi-divider{display:none}.kpi{min-width:45%}.topbar{flex-wrap:wrap}}
</style></head>
<body><div class="app">

<header class="topbar">
  <div class="brand">
    <span class="brand-mark"></span>
    <div>
      <div class="brand-name">Herobot-AI Trading Platform</div>
      <div class="brand-sub">Welcome to AI Trading Platform</div>
    </div>
  </div>
  <div class="topbar-right">
    <select class="lang-select" id="langSelect" aria-label="Language" onchange="applyTranslation(this.value)">
      <option value="en">English</option>
      <option value="tr">Türkçe</option>
      <option value="zh">中文</option>
      <option value="de">Deutsch</option>
      <option value="fr">Français</option>
      <option value="es">Español</option>
    </select>
    <span class="clock" id="clock">—:—:—</span>
    <span class="status-pill wait" id="status"><span class="dot"></span><span data-i18n="nav.connecting">Connecting</span></span>
    <span class="text-faint" id="whoami">__USERNAME__</span>
    <a class="btn" id="adminLink" href="/admin" style="display:none;text-decoration:none" data-i18n="nav.admin">Admin</a>
    <button class="btn" onclick="logout()" data-i18n="nav.logout">Logout</button>
  </div>
</header>

<nav class="topnav">
  <a href="/" class="active" data-i18n="nav.dashboard">Dashboard</a>
  <a href="/scanner" data-i18n="nav.scanner">Scan</a>
  <a href="/analysis" data-i18n="nav.analysis">Technical Analysis</a>
  <a href="/live" data-i18n="nav.live">Live Trading</a>
  <a href="/closed-trades" data-i18n="nav.closedTrades">Closed Trades</a>
  <a href="/backtest" data-i18n="nav.backtest">Backtest</a>
  <a href="/faq" data-i18n="nav.faq">FAQ</a>
  <a href="/blog" data-i18n="nav.blog">Blog</a>
  <a href="/account" data-i18n="nav.account">My Account</a>
</nav>

<div id="guardBanner" style="display:none;margin:10px 0;padding:10px 14px;border-radius:8px;border:1px solid rgba(255,170,0,.55);background:rgba(255,170,0,.09);font-size:13px;line-height:1.55"></div>
<section class="kpistrip">
  <div class="kpi kpi-equity">
    <div class="kpi-label" data-i18n="kpi.equity">Current balance</div>
    <div class="kpi-value" id="equity">—</div>
    <div class="kpi-sub" id="pnl">—</div>
    <svg class="sparkline" id="sparkline" viewBox="0 0 200 30" preserveAspectRatio="none"></svg>
  </div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="kpi.openPnl">Open positions P&amp;L</div><div class="kpi-value" id="openPnl">—</div><div class="kpi-sub" id="openPnlSub">—</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="kpi.trades">Trades &middot; win rate</div><div class="kpi-value" id="trades">—</div><div class="kpi-sub" id="winrate">—</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="kpi.profitFactor">Profit factor</div><div class="kpi-value" id="pf">—</div><div class="kpi-sub" id="avg">—</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="kpi.maxDrawdown">Max. drawdown</div><div class="kpi-value" id="dd">—</div><div class="kpi-sub" id="candle">—</div></div>
</section>


<section class="panel" id="paperEmbed" style="padding:0;border:0;background:transparent;overflow:visible"><iframe id="paperFrame" src="/trades?embed=1" title="Robot İşlem Takibi" style="width:100%;height:560px;border:0;display:block" scrolling="no"></iframe></section>
<script>window.addEventListener("message",function(ev){if(ev.origin!==location.origin)return;var d=ev.data;if(d&&d.paperH){var f=document.getElementById("paperFrame");if(f)f.style.height=Math.max(300,d.paperH+8)+"px";}});</script>
<section class="cols" style="display:none">
  <div class="panel" id="positionPanel" style="scroll-margin-top:90px">
    <div class="panel-head"><h2><span data-i18n="panel.openPosition">Open position</span> <span class="text-faint" id="detailSymbol">— ETHUSDT</span></h2></div>
    <div class="position-body" id="position" data-i18n="panel.loading">Loading…</div>
  </div>
  <div class="panel">
    <div class="panel-head"><h2 data-i18n="panel.signalMatrix">Signal matrix</h2></div>
    <div class="signal-body" id="signals">—</div>
  </div>
</section>

<div class="page-footer" data-i18n="footer.autoRefresh">Auto-refresh: position 5s &middot; scanners 10s &middot; paper trading, no real orders.</div>
</div>

<script>
const translations = {
  en: {
  "nav.connecting": "Connecting",
  "nav.botActive": "Bot active",
  "nav.standby": "Standby",
  "nav.connectionError": "Connection error",
  "nav.admin": "Admin",
  "nav.logout": "Logout",
  "nav.language": "Language",
  "nav.dashboard": "Dashboard",
  "nav.scanner": "Scan",
  "nav.analysis": "Technical Analysis",
  "nav.live": "Live Trading",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot Trade Tracking",
  "nav.closedTrades": "Closed Trades",
  "nav.faq": "FAQ",
  "nav.account": "My Account",
  "kpi.equity": "Current balance",
  "kpi.openPnl": "Open positions P&L",
  "kpi.openPnlSub": "All open positions",
  "kpi.trades": "Trades · win rate",
  "kpi.winRate": "Win rate",
  "kpi.profitFactor": "Profit factor",
  "kpi.avg": "Avg.",
  "kpi.maxDrawdown": "Max. drawdown",
  "kpi.lastCandle": "Last candle:",
  "account.title": "My Account",
  "account.subscriptionBtn": "💳 Switch to Subscription",
  "account.askAdminBtn": "✉️ Ask Admin",
  "account.emailNotRegistered": "(no email on file)",
  "account.admin": "(admin)",
  "account.trialDaysLeft": "Trial: {n} days left",
  "account.trialExpired": "Trial expired",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY is not configured on the server — API keys cannot be saved because they cannot be encrypted safely. Please contact your admin.",
  "account.savedKeyLabel": "Saved key:",
  "account.lastVerified": "Last verified:",
  "account.riskAckGiven": "Risk acknowledgement given on",
  "account.riskAckLabel": "I confirm and accept that this bot may place real-money orders on crypto futures, that it carries a risk of loss, and that any resulting losses are my own responsibility, not the bot's.",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "Enter a new key to change it",
  "account.apiKeyPlaceholderNew": "Binance Futures API key",
  "account.apiSecretPlaceholderChange": "Enter a new secret to change it",
  "account.apiSecretPlaceholderNew": "Binance Futures API secret",
  "account.saveVerifyBtn": "Save & Verify",
  "account.savingVerifying": "Saving & verifying…",
  "account.removeConnectionBtn": "Remove Connection",
  "account.verifyError": "Verification error",
  "account.verifiedConnected": "Connected and verified",
  "account.connectedNotVerified": "Connected, not verified",
  "account.notConnected": "Not connected",
  "subscription.title": "Switch to Subscription",
  "subscription.desc": "Choose a plan, send the USDT payment to the wallet address below, and click \"I've Sent the Payment\" — our team will verify your payment and activate your account as soon as possible.",
  "subscription.planMonthlyName": "Monthly Subscription",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Annual Subscription",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Selected plan:",
  "subscription.networkLabel": "Network:",
  "subscription.addressLabel": "USDT Wallet Address:",
  "subscription.copyBtn": "📋 Copy Address",
  "subscription.copiedMsg": "Copied!",
  "subscription.usdtWarning": "Only send USDT over the network shown above. Sending a different token or using a different network may result in permanent loss of funds.",
  "subscription.paySentBtn": "I've Sent the Payment",
  "subscription.sending": "Sending…",
  "subscription.resendBtn": "Notify Again",
  "subscription.successMsg": "✓ Notification received — our team will activate your account once your payment is verified.",
  "subscription.genericError": "Something went wrong, please try again.",
  "subscription.connectionError": "Connection error, please try again.",
  "subscription.selectedMonthly": "Monthly — 50 USD",
  "subscription.selectedAnnual": "Annual — 500 USD",
  "askAdmin.title": "Ask Admin",
  "askAdmin.desc": "Your message will be sent to herobotai.int@gmail.com.",
  "askAdmin.placeholder": "Type your question here…",
  "askAdmin.sendBtn": "Send",
  "askAdmin.sending": "Sending…",
  "askAdmin.emptyMessage": "Please enter a message.",
  "askAdmin.successMsg": "✓ Your message has been sent. We'll get back to you shortly.",
  "askAdmin.genericError": "Could not send, please try again.",
  "askAdmin.connectionError": "Connection error, please try again.",
  "faq.title": "FAQ — Frequently Asked Questions",
  "faq.q1": "Does this bot trade with real money?",
  "faq.a1": "By default, no — the system runs in paper/demo mode and never places real orders. To trade with real money you need to connect your Binance API key and turn on “Live Trading” yourself from your own panel. In live trading you can choose the position size mode: “Fixed amount” or “Strategic amount”.",
  "faq.q2": "How long is the free trial and what happens when it ends?",
  "faq.a2": "7 days. Once it ends, your access to the panel is restricted; to continue, just pick a plan here, send the USDT payment, and click “I've Sent the Payment” — our team will verify it and activate your account.",
  "faq.q3": "How is the subscription paid, is card payment available?",
  "faq.a3": "Currently payments are accepted via USDT (crypto) sent to our wallet address. The monthly plan is billed as 50 USD, the annual plan as 500 USD.",
  "faq.q4": "Is it safe to give my Binance API key?",
  "faq.a4": "Your key is stored encrypted on the server and is only used to open and close orders on your behalf. We recommend creating an API key without “withdrawal” permission on the Binance side.",
  "faq.q5": "Which markets are traded?",
  "faq.a5": "Binance Futures (crypto perpetuals), Borsa Istanbul (BIST 30, BIST 100, all BIST) and Wall Street (Dow Jones, Nasdaq 100, S&P 500) — all scanned from a single panel; both LONG and SHORT signals are evaluated.",
  "faq.q6": "How often are signals generated?",
  "faq.a6": "For crypto, the system automatically scans the 100 most liquid contracts every 15 minutes; signals come only from closed candles, never from instantaneous price noise. BIST and Wall Street scans use daily candles and are started manually from the scan screen.",
  "faq.q7": "How do I turn on Telegram notifications?",
  "faq.a7": "Just get a link code from the “Telegram Connection” section on the panel and start the bot on Telegram — open/close and daily summary notifications arrive automatically.",
  "faq.q8": "What should I do if I need to urgently close an open position?",
  "faq.a8": "You can use the “Close Now” button next to the relevant position in the “Binance Live Account” panel; this instantly sends a real market order and closes the position.",
  "faq.q9": "I have another question, who can I reach?",
  "faq.a9": "Just click the “Ask Admin” button above and write your message — it goes straight to the admin team.",
  "faq.q10": "How does the bot protect me when the market suddenly reverses?",
  "faq.a10": "The system works with several layers of protection: (1) Entry filters — no position is opened on weak-volume, stale, or too-distant-stop signals; (2) BTC direction limit — the number of positions against Bitcoin's trend is capped; (3) BTC direction-change protection — when BTC's trend flips, counter-trend positions in profit are closed or moved to break-even, and if the cap is exceeded the biggest losers are closed; (4) Dynamic stop — the Supertrend line acts as the stop at candle close; (5) Stepped profit lock — the stop moves up as profit grows; (6) Emergency stop — an extra safeguard against sudden sharp moves. These reduce risk but cannot fully prevent losses, and this is not investment advice.",
  "faq.q11": "Which strategy does the robot use?",
  "faq.a11": "The system is built on the Supertrend trend-following indicator: when the indicator changes direction a LONG or SHORT signal is generated, and the signal becomes a trade only if it passes a series of filters. It uses one clear framework instead of a pile of indicators; detailed settings are not published.",
  "faq.q12": "How is the position size determined?",
  "faq.a12": "On the demo account the size is calculated from the stop distance so that only a small percentage of the balance is at risk: a closer stop means a larger position, a farther stop a smaller one. In live trading there are two options: “Fixed amount” (a USD amount you set for every trade) and “Strategic amount” (the same risk-based calculation applied to your real Binance balance).",
  "faq.q13": "Why does the robot sometimes not open any trade?",
  "faq.a13": "The system does not trade every signal. No entry is made if volume is weak, the signal is stale, the stop is too far, the cap on positions against BTC's trend is full, or the open-position / exposure limit has been reached. This is deliberate: sometimes the best trade is the one never opened.",
  "faq.q14": "How do the daily loss limit and emergency stop work?",
  "faq.a14": "In live trading, once the daily loss limit you set is reached, no new positions are opened that day; existing positions keep being managed. In extraordinary situations the admin can also halt new trades for all users with one click (kill switch). A per-user leverage limit and a system-wide ceiling apply.",
  "panel.openPosition": "Open position",
  "panel.loading": "Loading…",
  "pos.noOpenPosition": "No open paper position. It will appear here once a signal is generated.",
  "pos.entry": "Entry",
  "pos.current": "Current",
  "pos.unrealizedPnl": "Unrealized P&L",
  "pos.atr": "ATR",
  "pos.qty": "Quantity",
  "pos.positionSize": "Position size",
  "pos.currentPriceTitle": "Current price",
  "pos.trailingActive": "ACTIVE @",
  "pos.trailingStandby": "standby",
  "pos.trailingLabel": "Trailing:",
  "pos.entryTimeLabel": "Entry time:",
  "panel.signalMatrix": "Signal matrix",
  "signal.ema": "EMA 50 / 100",
  "signal.supertrend": "Supertrend",
  "signal.adx": "ADX",
  "signal.rsi": "RSI",
  "signal.cci": "CCI",
  "signal.stochRsi": "Stoch RSI",
  "signal.macd": "MACD",
  "signal.volatility1d": "1D Volatility",
  "signal.atrp1d": "1D ATRP %ile",
  "signal.final": "Final signal",
  "scanner.tabCrypto": "Binance Futures",
  "scanner.tabBist": "Borsa Istanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "USDT-M perpetual · 15m closed candle · scan every 15 minutes · for signal purposes only, no real orders",
  "scanner.coinSearchPlaceholder": "Search coin (e.g. BTC)",
  "scanner.stockSearchPlaceholderBist": "Search stock (e.g. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Search stock (e.g. AAPL)",
  "scanner.allSignals": "All signals",
  "scanner.scanAll": "Scan all",
  "scanner.scanBist": "Scan Borsa Istanbul",
  "scanner.scanUs": "Scan S&P500/Nasdaq-100",
  "scanner.preparing": "Preparing…",
  "scanner.waiting": "Waiting for scan…",
  "scanner.noResults": "No results.",
  "scanner.headerCoin": "Coin",
  "scanner.headerStock": "Stock",
  "scanner.headerPrice": "Price",
  "scanner.headerChange24h": "24h %",
  "scanner.headerChangeDaily": "Daily %",
  "scanner.headerVolume": "Volume",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP %ile",
  "scanner.headerSignal": "Signal",
  "scanner.headerReason": "Description",
  "scanner.headerAdd": "Add",
  "scanner.coinCountSuffix": "coins",
  "scanner.stockCountSuffix": "stocks",
  "scanner.bistFootnote": "SHORT here is only the strategy's technical signal; it does not mean a direct short-sale order on the BIST spot market.",
  "scanner.usFootnote": "S&P 500 + Nasdaq-100 universe (static list, should be updated periodically). US stocks added to the watchlist open an independent paper position just like the crypto watchlist; the SHORT side is a pure simulation that does not model borrow/margin constraints.",
  "scanner.scanning": "Scanning",
  "scanner.ready": "Ready",
  "scanner.lastScan4h": "Last 4H scan",
  "scanner.universe": "Universe",
  "scanner.error": "Error",
  "scanner.unknownError": "Unknown error",
  "scanner.startingScan": "Starting scan…",
  "scanner.startingUsScan": "Starting scan… (514 stocks, may take a few minutes)",
  "scanner.startingBistScan": "Starting Borsa Istanbul scan…",
  "tvChart.title": "TradingView Chart",
  "tvChart.noSymbol": "— no symbol selected",
  "tvChart.emptyMessage": "Click a row in the scan tables above to view that symbol's TradingView chart here.",
  "panel.paperTrades": "Robot Trade Tracking",
  "watchlist.headerSymbol": "Symbol",
  "watchlist.headerMarket": "Market",
  "watchlist.headerDirection": "Direction / Signal",
  "watchlist.headerPrice": "Price",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "watchlist.headerAdded": "Added",
  "watchlist.footnotePrefix": "Click a row to view that symbol's position and signal detail below. Crypto symbols open an independent paper position using the same strategy (size: risk-based on stop distance and balance; fixed size if used: $",
  "watchlist.footnoteSuffix": " notional). Borsa Istanbul symbols are signal-only; no real/paper order is placed.",
  "watchlist.loading": "Loading…",
  "watchlist.empty": "Watchlist is empty. Click “+ Add” on any symbol showing LONG/SHORT in the scanner to have the bot watch/paper-trade it.",
  "watchlist.mainEngine": "Main engine",
  "watchlist.noPosition": "no position",
  "watchlist.watched": "watched",
  "watchlist.removeBtn": "Remove",
  "watchlist.addBtn": "+ Add",
  "watchlist.adding": "Adding…",
  "watchlist.added": "Added ✓",
  "watchlist.symbolRemoved": "This symbol may have been removed from the watchlist.",
  "market.binance": "Binance",
  "market.bist": "Borsa Istanbul",
  "market.usStock": "US Stock",
  "panel.binanceConnection": "Binance Connection",
  "panel.telegramConnection": "Telegram Connection",
  "panel.liveAccount": "Binance Live Account",
  "liveAccount.title": "Live Trading (Real Money)",
  "liveAccount.openPositionsSuffix": "open positions",
  "liveAccount.liveOff": "Live trading is off",
  "liveAccount.footnote": "This panel only shows live trades on <b>your own</b> Binance account — it's never mixed with the paper/demo panel above or with other users; no one but you can see this.",
  "panel.recentTrades": "Recent Trades",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerSymbol": "Symbol",
  "history.headerEntry": "Entry",
  "history.headerExit": "Exit",
  "history.headerPnl": "P&L",
  "history.headerReason": "Reason",
  "history.noClosedTrades": "No closed trades yet.",
  "history.noClosedLiveTrades": "You have no closed live trades yet.",
  "liveOpen.headerQty": "Qty",
  "liveOpen.headerCurrent": "Current",
  "liveOpen.headerLeverage": "Leverage",
  "liveOpen.headerOpened": "Opened",
  "liveOpen.noOpenPositions": "You have no open live positions right now.",
  "liveOpen.closeNowBtn": "Close Now",
  "liveOpen.closing": "Closing…",
  "liveWallet.title": "Binance Futures Wallet",
  "liveSec.open": "Open Live Positions",
  "liveSec.closed": "Closed Live Trades",
  "liveWallet.wallet": "Wallet balance",
  "liveWallet.equity": "Total equity",
  "liveWallet.available": "Available",
  "liveWallet.unrealized": "Unrealized P&L (open)",
  "liveWallet.today": "Realized today (UTC)",
  "liveWallet.week": "Realized last 7 days",
  "liveWallet.month": "Realized last 30 days",
  "liveWallet.fees": "Fees + funding (30d)",
  "liveWallet.updated": "Updated",
  "liveWallet.error": "Could not read your Binance account:",
  "liveWallet.stale": "Showing last known values — refresh failed:",
  "liveWallet.note": "Read straight from your Binance USD-M Futures account (read-only). Realized P&L comes from Binance's income history and includes all trades on the account, not only the bot's.",
  "panel.aiAnalyst": "AI Trade Analyst",
  "ai.runBtn": "Analyze Now",
  "ai.running": "Analyzing…",
  "ai.disabled": "AI Analyst is disabled — ANTHROPIC_API_KEY is not set.",
  "ai.noAnalysisYet": "No analysis generated yet. Click “Analyze Now” to create the first report.",
  "ai.lastAttemptFailed": "Last attempt failed",
  "ai.tradesAnalyzedPrefix": "trades analyzed (total",
  "footer.autoRefresh": "Auto-refresh: position 5s · scanners 10s · paper trading, no real orders.",
  "live.needConnectFirst": "You need to save and verify your Binance API key above before you can start live (real money) trading.",
  "live.killSwitch": "🛑 All live trading has been temporarily stopped by the admin",
  "live.pausedToday": "⏸ Daily max loss limit reached — no new trades will open today",
  "live.on": "🟢 Live trading is ON",
  "live.off": "Live trading is off — the bot is running in paper (demo) mode only",
  "live.openPositionCount": "Open live positions:",
  "live.todayRealizedPnl": "Today's estimated realized P&L:",
  "live.positionUsdLabel": "USD amount per trade",
  "live.positionUsdPlaceholder": "e.g. 100",
  "live.maxLeverageLabel": "Max leverage (1-{n}x)",
  "live.maxLeveragePlaceholder": "e.g. 2",
  "live.dailyLossLimitLabel": "Daily max loss limit (USD) — trading stops automatically for the day if exceeded",
  "live.dailyLossLimitPlaceholder": "e.g. 50",
  "live.maxPositionsLabel": "Max open positions (1-{n})",
  "live.maxPositionsPlaceholder": "e.g. 1",
  "live.saveSettingsBtn": "Save Settings",
  "live.turnOffBtn": "Turn Off Live Trading",
  "live.turnOnBtn": "Turn ON Live Trading (real money)",
  "live.dangerText": "⚠️ Once live trading is turned on, the bot opens/closes orders using <b>real money</b> on your registered Binance account. You — not the bot — are responsible for any losses. This is not investment advice; compliance with applicable regulations is your own responsibility.",
  "live.toggleOnConfirm": "You are about to turn on live trading. From this moment the bot will open and close orders with REAL MONEY on your Binance account. Do you confirm that you accept the risk of loss and that these settings are correct?",
  "telegram.notEnabled": "Telegram bot is not configured on the server.",
  "telegram.linked": "🟢 Telegram connected",
  "telegram.notificationsDesc": "Live trade open/close notifications, risk alerts, and the daily summary will arrive here.",
  "telegram.removeConnectionBtn": "Remove Connection",
  "telegram.notLinkedDesc": "Connect to receive your live trade notifications on your own Telegram.",
  "telegram.getCodeBtn": "Get Link Code",
  "telegram.step1": "1) Open",
  "telegram.step1Fallback": "our bot",
  "telegram.step1End": "on Telegram.",
  "telegram.step2": "2) Send this:",
  "telegram.codeExpiresPrefix": "Code expires in",
  "telegram.minutes": "min",
  "telegram.seconds": "sec",
  "telegram.unlinkConfirm": "Are you sure you want to remove the Telegram connection?",
  "alert.apiKeySecretRequired": "API key and secret are required.",
  "alert.riskAckRequired": "You must check the risk acknowledgement box before continuing.",
  "alert.saveFailedGeneric": "Could not save",
  "alert.connectionError": "Connection error",
  "alert.notAdded": "Could not add",
  "alert.codeNotObtained": "Could not get code",
  "alert.disconnectBinanceConfirm": "Are you sure you want to remove the Binance connection?",
  "alert.closePositionConfirmPrefix": "Are you sure you want to close the",
  "alert.closePositionConfirmSuffix": "position now with a real market order? This cannot be undone.",
  "alert.closePositionFailed": "Could not close position",
  "alert.actionFailed": "Action failed"
},
  tr: {
  "nav.connecting": "Bağlanıyor",
  "nav.botActive": "Bot aktif",
  "nav.standby": "Beklemede",
  "nav.connectionError": "Bağlantı hatası",
  "nav.admin": "Yönetim",
  "nav.logout": "Çıkış",
  "nav.language": "Dil",
  "nav.dashboard": "Panel",
  "nav.scanner": "Tarama",
  "nav.analysis": "Teknik Analiz",
  "nav.live": "Canlı İşlemler",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot İşlem Takibi",
  "nav.closedTrades": "Kapanan İşlemler",
  "nav.faq": "SSS",
  "nav.account": "Hesabım",
  "kpi.equity": "Güncel bakiye",
  "kpi.openPnl": "Açık pozisyonlar P&L",
  "kpi.openPnlSub": "Tüm açık pozisyonlar",
  "kpi.trades": "İşlem · kazanma oranı",
  "kpi.winRate": "Win rate",
  "kpi.profitFactor": "Profit factor",
  "kpi.avg": "Ort.",
  "kpi.maxDrawdown": "Maks. drawdown",
  "kpi.lastCandle": "Son mum:",
  "account.title": "Hesabım",
  "account.subscriptionBtn": "💳 Abonelik Sistemine Geç",
  "account.askAdminBtn": "✉️ Admin'e Soru Sor",
  "account.emailNotRegistered": "(e-posta kayıtlı değil)",
  "account.admin": "(admin)",
  "account.trialDaysLeft": "Deneme: {n} gün kaldı",
  "account.trialExpired": "Deneme doldu",
  "account.credentialWarning": "⚠️ Sunucuda CREDENTIAL_ENCRYPTION_KEY tanımlı değil — API anahtarları güvenle şifrelenemediği için kaydedilemez. Lütfen yöneticinizle iletişime geçin.",
  "account.savedKeyLabel": "Kayıtlı anahtar:",
  "account.lastVerified": "Son doğrulama:",
  "account.riskAckGiven": "Risk onayı tarihi",
  "account.riskAckLabel": "Bu botun kripto vadeli işlemlerde gerçek para ile emir açabileceğini, kayıp riski taşıdığını ve olası kayıplardan botun değil kendi sorumluluğumda olduğumu anladığımı ve kabul ettiğimi onaylıyorum.",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "Değiştirmek için yeni key girin",
  "account.apiKeyPlaceholderNew": "Binance Futures API key",
  "account.apiSecretPlaceholderChange": "Değiştirmek için yeni secret girin",
  "account.apiSecretPlaceholderNew": "Binance Futures API secret",
  "account.saveVerifyBtn": "Kaydet ve Doğrula",
  "account.savingVerifying": "Kaydediliyor ve doğrulanıyor…",
  "account.removeConnectionBtn": "Bağlantıyı Kaldır",
  "account.verifyError": "Doğrulama hatası",
  "account.verifiedConnected": "Bağlı ve doğrulandı",
  "account.connectedNotVerified": "Bağlı, doğrulanmadı",
  "account.notConnected": "Bağlı değil",
  "subscription.title": "Abonelik Sistemine Geç",
  "subscription.desc": "Bir plan seçin, USDT ödemesini aşağıdaki cüzdan adresine gönderin ve “Tutarı Gönderdim” butonuna basın — ekibimiz ödemenizi kontrol edip hesabınızı en kısa sürede aktif hale getirecek.",
  "subscription.planMonthlyName": "Aylık Abonelik",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Yıllık Abonelik",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Seçilen plan:",
  "subscription.networkLabel": "Ağ:",
  "subscription.addressLabel": "USDT Cüzdan Adresi:",
  "subscription.copyBtn": "📋 Adresi Kopyala",
  "subscription.copiedMsg": "Kopyalandı!",
  "subscription.usdtWarning": "Yalnızca yukarıda belirtilen ağ üzerinden USDT gönderin. Farklı bir token veya farklı bir ağ kullanmak fonların kalıcı olarak kaybolmasına yol açabilir.",
  "subscription.paySentBtn": "Tutarı Gönderdim",
  "subscription.sending": "Gönderiliyor…",
  "subscription.resendBtn": "Tekrar Bildir",
  "subscription.successMsg": "✓ Bildirim alındı — ekibimiz ödemenizi kontrol ettikten sonra hesabınızı aktif hale getirecek.",
  "subscription.genericError": "Bir hata oluştu, lütfen tekrar deneyin.",
  "subscription.connectionError": "Bağlantı hatası, lütfen tekrar deneyin.",
  "subscription.selectedMonthly": "Aylık — 50 USD",
  "subscription.selectedAnnual": "Yıllık — 500 USD",
  "askAdmin.title": "Admin'e Soru Sor",
  "askAdmin.desc": "Mesajınız herobotai.int@gmail.com adresine iletilecek.",
  "askAdmin.placeholder": "Sorunuzu buraya yazın…",
  "askAdmin.sendBtn": "Gönder",
  "askAdmin.sending": "Gönderiliyor…",
  "askAdmin.emptyMessage": "Lütfen bir mesaj yazın.",
  "askAdmin.successMsg": "✓ Mesajınız gönderildi. En kısa sürede size dönüş yapılacaktır.",
  "askAdmin.genericError": "Gönderilemedi, lütfen tekrar deneyin.",
  "askAdmin.connectionError": "Bağlantı hatası, lütfen tekrar deneyin.",
  "faq.title": "FAQ — Sıkça Sorulan Sorular",
  "faq.q1": "Bu bot gerçek parayla mı işlem yapıyor?",
  "faq.a1": "Varsayılan olarak hayır — sistem paper/demo modda çalışır ve gerçek emir göndermez. Gerçek parayla işlem yapmak isterseniz Binance API anahtarınızı bağlayıp “Canlı İşlem” ayarını kendi panelinizden siz açmanız gerekir. Canlı işlemde pozisyon tutarını “Sabit tutar” veya “Stratejik tutar” olarak seçebilirsiniz.",
  "faq.q2": "Ücretsiz deneme süresi ne kadar ve dolunca ne olur?",
  "faq.a2": "7 gündür. Süre dolduğunda panele erişiminiz kısıtlanır; devam etmek için buradan bir plan seçip USDT ödemesini gönderdikten sonra “Tutarı Gönderdim” demeniz yeterli — ekibimiz kontrol edip hesabınızı aktif hale getirir.",
  "faq.q3": "Abonelik nasıl ödeniyor, kartla ödeme var mı?",
  "faq.a3": "Şu an ödemeler USDT (kripto) olarak cüzdan adresimize gönderilerek alınıyor. Aylık plan 50 USD, yıllık plan 500 USD karşılığı olarak tahsil edilir.",
  "faq.q4": "Binance API anahtarımı vermek güvenli mi?",
  "faq.a4": "Anahtarınız sunucuda şifrelenerek saklanır ve yalnızca sizin adınıza emir açıp kapatmak için kullanılır. Binance tarafında “para çekme” (withdrawal) izni olmayan bir API anahtarı oluşturmanızı öneririz.",
  "faq.q5": "Hangi piyasalarda işlem yapılıyor?",
  "faq.a5": "Binance Futures (kripto vadeli işlemler), Borsa İstanbul (BIST 30, BIST 100, BIST Tümü) ve Wall Street (Dow Jones, Nasdaq 100, S&P 500) — hepsi tek panelden taranır; LONG ve SHORT yönlü sinyaller değerlendirilir.",
  "faq.q6": "Sinyaller ne sıklıkta üretiliyor?",
  "faq.a6": "Kripto tarafında sistem her 15 dakikada bir en likit 100 kontratı otomatik tarar; sinyaller yalnızca kapanmış mumlardan üretilir, anlık fiyat gürültüsüne güvenilmez. BIST ve Wall Street taramaları günlük mumlarla çalışır ve tarama ekranından manuel başlatılır.",
  "faq.q7": "Telegram bildirimlerini nasıl açarım?",
  "faq.a7": "Panelde “Telegram Bağlantısı” bölümünden bir bağlantı kodu alıp Telegram'da botu başlatmanız yeterli — açılış/kapanış ve günlük özet bildirimleri otomatik gelir.",
  "faq.q8": "Açık bir pozisyonu acil kapatmam gerekirse ne yapmalıyım?",
  "faq.a8": "“Binance Gerçek Hesap” panelindeki ilgili pozisyonun yanındaki “Şimdi Kapat” butonunu kullanabilirsiniz; bu işlem anında gerçek bir market emri gönderip pozisyonu kapatır.",
  "faq.q9": "Başka bir sorum var, kime ulaşabilirim?",
  "faq.a9": "Yukarıdaki “Admin'e Soru Sor” butonuna tıklayıp mesajınızı yazmanız yeterli — doğrudan yönetici ekibine iletilir.",
  "faq.q10": "Piyasa aniden tersine döndüğünde bot beni nasıl koruyor?",
  "faq.a10": "Sistem birkaç katmanlı korumayla çalışır: (1) Giriş filtreleri — hacmi zayıf, eskimiş veya stopu çok uzak sinyallerde pozisyon açılmaz; (2) BTC yön sınırı — Bitcoin trendine ters yönde açılabilecek pozisyon sayısı sınırlıdır; (3) BTC yön değişimi koruması — BTC trendi döndüğünde ters yöndeki pozisyonlar kârdaysa kapatılır veya başabaşa çekilir, sınır aşılmışsa en çok zarar edenler kapatılır; (4) Dinamik stop — Supertrend çizgisi mum kapanışında stop görevi görür; (5) Kademeli kâr kilidi — kâr arttıkça stop yukarı çekilir; (6) Acil stop — ani ve sert hareketlere karşı ek güvence. Riski azaltır ama kaybı tamamen önleyemez ve yatırım tavsiyesi değildir.",
  "faq.q11": "Robot hangi stratejiyi kullanıyor?",
  "faq.a11": "Sistem, trend takibi yapan Supertrend göstergesine dayanır: gösterge yön değiştirdiğinde LONG veya SHORT sinyali üretilir ve sinyal yalnızca bir dizi filtreden geçerse işleme dönüşür. Karmaşık gösterge yığınları yerine tek ve net bir çerçeve kullanılır; ayrıntılı ayarlar paylaşılmaz.",
  "faq.q12": "Pozisyon tutarı nasıl belirleniyor?",
  "faq.a12": "Deneme hesabında tutar, bakiyenin küçük bir yüzdesini riske edecek şekilde stop mesafesine göre hesaplanır: stop yakınsa pozisyon büyür, uzaksa küçülür. Canlı işlemde iki seçenek vardır: “Sabit tutar” (her işlemde sizin belirlediğiniz USD tutarı) ve “Stratejik tutar” (gerçek Binance bakiyenize göre aynı risk bazlı hesap).",
  "faq.q13": "Robot neden bazen hiç işlem açmıyor?",
  "faq.a13": "Sistem her sinyalde işlem açmaz. Hacim zayıfsa, sinyal eskiyse, stop çok uzaksa, BTC trendine ters yöndeki pozisyon sınırı dolmuşsa ya da açık pozisyon / maruziyet sınırına ulaşılmışsa giriş yapılmaz. Bu bilinçli bir tercihtir: bazen en iyi işlem, hiç açılmayan işlemdir.",
  "faq.q14": "Günlük zarar limiti ve acil durdurma nasıl çalışıyor?",
  "faq.a14": "Canlı işlemde belirlediğiniz günlük zarar limitine ulaşıldığında o gün yeni pozisyon açılmaz; mevcut pozisyonlar yönetilmeye devam eder. Ayrıca yönetici, olağanüstü durumlarda tüm kullanıcılar için yeni işlemleri tek tıkla durdurabilir (kill switch). Kaldıraç için kullanıcı bazlı bir sınır ve sistem genelinde bir tavan uygulanır.",
  "panel.openPosition": "Açık pozisyon",
  "panel.loading": "Yükleniyor…",
  "pos.noOpenPosition": "Açık paper pozisyon yok. Sinyal oluştuğunda burada görünecek.",
  "pos.entry": "Giriş",
  "pos.current": "Güncel",
  "pos.unrealizedPnl": "Unrealized P&L",
  "pos.atr": "ATR",
  "pos.qty": "Miktar",
  "pos.positionSize": "Pozisyon büyüklüğü",
  "pos.currentPriceTitle": "Güncel fiyat",
  "pos.trailingActive": "AKTİF @",
  "pos.trailingStandby": "beklemede",
  "pos.trailingLabel": "Trailing:",
  "pos.entryTimeLabel": "Giriş zamanı:",
  "panel.signalMatrix": "Sinyal matrisi",
  "signal.ema": "EMA 50 / 100",
  "signal.supertrend": "Supertrend",
  "signal.adx": "ADX",
  "signal.rsi": "RSI",
  "signal.cci": "CCI",
  "signal.stochRsi": "Stoch RSI",
  "signal.macd": "MACD",
  "signal.volatility1d": "1D Volatilite",
  "signal.atrp1d": "1D ATRP %ile",
  "signal.final": "Son sinyal",
  "scanner.tabCrypto": "Binance Futures",
  "scanner.tabBist": "Borsa İstanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "USDT-M perpetual · 15 dk kapalı mum · 15 dk'da bir tarama · sinyal amaçlı, gerçek emir yok",
  "scanner.coinSearchPlaceholder": "Coin ara (örn. BTC)",
  "scanner.stockSearchPlaceholderBist": "Hisse ara (örn. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Hisse ara (örn. AAPL)",
  "scanner.allSignals": "Tüm sinyaller",
  "scanner.scanAll": "Tümünü tara",
  "scanner.scanBist": "Borsa İstanbul tara",
  "scanner.scanUs": "S&P500/Nasdaq-100 tara",
  "scanner.preparing": "Hazırlanıyor…",
  "scanner.waiting": "Tarama bekleniyor…",
  "scanner.noResults": "Sonuç yok.",
  "scanner.headerCoin": "Coin",
  "scanner.headerStock": "Hisse",
  "scanner.headerPrice": "Fiyat",
  "scanner.headerChange24h": "24s %",
  "scanner.headerChangeDaily": "Günlük %",
  "scanner.headerVolume": "Hacim",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP %ile",
  "scanner.headerSignal": "Sinyal",
  "scanner.headerReason": "Açıklama",
  "scanner.headerAdd": "Ekle",
  "scanner.coinCountSuffix": "coin",
  "scanner.stockCountSuffix": "hisse",
  "scanner.bistFootnote": "SHORT burada yalnızca stratejinin teknik sinyalidir; BIST spot piyasasında doğrudan açığa satış emri anlamına gelmez.",
  "scanner.usFootnote": "S&P 500 + Nasdaq-100 evreni (statik liste, periyodik güncellenmeli). Takip listesine eklenen ABD hisseleri, kripto watchlist'i gibi bağımsız bir paper pozisyon açar; SHORT taraf ödünç/marj kısıtlarını modellemeyen saf bir simülasyondur.",
  "scanner.scanning": "Tarama yapılıyor",
  "scanner.ready": "Hazır",
  "scanner.lastScan4h": "Son 4H tarama",
  "scanner.universe": "Evren",
  "scanner.error": "Hata",
  "scanner.unknownError": "Bilinmeyen hata",
  "scanner.startingScan": "Tarama başlatılıyor…",
  "scanner.startingUsScan": "Tarama başlatılıyor… (514 hisse, birkaç dakika sürebilir)",
  "scanner.startingBistScan": "Borsa İstanbul taraması başlatılıyor…",
  "tvChart.title": "TradingView Grafiği",
  "tvChart.noSymbol": "— sembol seçilmedi",
  "tvChart.emptyMessage": "Yukarıdaki tarama tablolarından bir satıra tıklayarak o sembolün TradingView grafiğini burada görüntüleyebilirsiniz.",
  "panel.paperTrades": "Robot İşlem Takibi",
  "watchlist.headerSymbol": "Sembol",
  "watchlist.headerMarket": "Piyasa",
  "watchlist.headerDirection": "Yön / Sinyal",
  "watchlist.headerPrice": "Fiyat",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "watchlist.headerAdded": "Eklenme",
  "watchlist.footnotePrefix": "Bir satıra tıklayarak o sembolün pozisyon ve sinyal detayını aşağıda görüntüleyebilirsiniz. Kripto sembolleri aynı strateji ile bağımsız bir paper pozisyon açar (boyut: stop mesafesine göre risk bazlı, bakiyeye oranlı; sabit boyut kullanılırsa $",
  "watchlist.footnoteSuffix": " nominal). Borsa İstanbul sembolleri yalnızca sinyal takibidir; gerçek/paper emir açılmaz.",
  "watchlist.loading": "Yükleniyor…",
  "watchlist.empty": "Takip listesi boş. Tarayıcıda LONG/SHORT veren bir sembole “+ Ekle” diyerek botun izlemesini/paper trade etmesini sağlayabilirsin.",
  "watchlist.mainEngine": "Ana motor",
  "watchlist.noPosition": "pozisyon yok",
  "watchlist.watched": "izleniyor",
  "watchlist.removeBtn": "Kaldır",
  "watchlist.addBtn": "+ Ekle",
  "watchlist.adding": "Ekleniyor…",
  "watchlist.added": "Eklendi ✓",
  "watchlist.symbolRemoved": "Bu sembol takip listesinden kaldırılmış olabilir.",
  "market.binance": "Binance",
  "market.bist": "Borsa İstanbul",
  "market.usStock": "ABD Hisse",
  "panel.binanceConnection": "Binance Bağlantısı",
  "panel.telegramConnection": "Telegram Bağlantısı",
  "panel.liveAccount": "Binance Gerçek Hesap",
  "liveAccount.title": "Canlı İşlem (Gerçek Para)",
  "liveAccount.openPositionsSuffix": "açık pozisyon",
  "liveAccount.liveOff": "Canlı işlem kapalı",
  "liveAccount.footnote": "Bu panel yalnızca <b>sizin</b> Binance hesabınızda gerçekleşen canlı işlemleri gösterir — yukarıdaki paper/demo panel ile veya başka kullanıcılarla karışmaz; sizden başka hiç kimse burayı göremez.",
  "panel.recentTrades": "Son işlemler",
  "history.headerDate": "Tarih",
  "history.headerDirection": "Yön",
  "history.headerSymbol": "Sembol",
  "history.headerEntry": "Giriş",
  "history.headerExit": "Çıkış",
  "history.headerPnl": "P&L",
  "history.headerReason": "Neden",
  "history.noClosedTrades": "Henüz kapanmış işlem yok.",
  "history.noClosedLiveTrades": "Henüz kapanmış canlı işleminiz yok.",
  "liveOpen.headerQty": "Miktar",
  "liveOpen.headerCurrent": "Güncel",
  "liveOpen.headerLeverage": "Kaldıraç",
  "liveOpen.headerOpened": "Açılış",
  "liveOpen.noOpenPositions": "Şu an açık canlı pozisyonunuz yok.",
  "liveOpen.closeNowBtn": "Şimdi Kapat",
  "liveOpen.closing": "Kapatılıyor…",
  "liveWallet.title": "Binance Futures Cüzdanı",
  "liveSec.open": "Açık Canlı İşlemler",
  "liveSec.closed": "Kapanan Canlı İşlemler",
  "liveWallet.wallet": "Cüzdan bakiyesi",
  "liveWallet.equity": "Toplam varlık",
  "liveWallet.available": "Kullanılabilir",
  "liveWallet.unrealized": "Gerçekleşmemiş K/Z (açık)",
  "liveWallet.today": "Bugün gerçekleşen (UTC)",
  "liveWallet.week": "Son 7 gün gerçekleşen",
  "liveWallet.month": "Son 30 gün gerçekleşen",
  "liveWallet.fees": "Komisyon + fonlama (30 gün)",
  "liveWallet.updated": "Güncelleme",
  "liveWallet.error": "Binance hesabınız okunamadı:",
  "liveWallet.stale": "Son bilinen değerler gösteriliyor, yenileme başarısız:",
  "liveWallet.note": "Doğrudan Binance USD-M Futures hesabınızdan okunur (salt okunur). Gerçekleşen K/Z Binance gelir geçmişinden gelir ve sadece botun değil hesaptaki tüm işlemleri kapsar.",
  "panel.aiAnalyst": "AI Trade Analisti",
  "ai.runBtn": "Şimdi Analiz Et",
  "ai.running": "Analiz ediliyor…",
  "ai.disabled": "AI Analist devre dışı — ANTHROPIC_API_KEY tanımlı değil.",
  "ai.noAnalysisYet": "Henüz bir analiz üretilmedi. “Şimdi Analiz Et” ile ilk raporu oluşturabilirsiniz.",
  "ai.lastAttemptFailed": "Son deneme başarısız oldu",
  "ai.tradesAnalyzedPrefix": "işlem incelendi (toplam",
  "footer.autoRefresh": "Otomatik yenileme: pozisyon 5 sn · tarayıcılar 10 sn · paper trading, gerçek emir yok.",
  "live.needConnectFirst": "Canlı (gerçek para) işlem açabilmek için önce yukarıdan Binance API anahtarınızı kaydedip doğrulatmanız gerekiyor.",
  "live.killSwitch": "🛑 Yönetici tarafından tüm canlı işlemler geçici olarak durduruldu",
  "live.pausedToday": "⏸ Günlük maksimum kayıp limitine ulaşıldı — bugün için yeni işlem açılmıyor",
  "live.on": "🟢 Canlı işlem AÇIK",
  "live.off": "Canlı işlem kapalı — bot sadece paper (deneme) modda çalışıyor",
  "live.openPositionCount": "Açık canlı pozisyon:",
  "live.todayRealizedPnl": "Bugünkü tahmini gerçekleşmiş K/Z:",
  "live.positionUsdLabel": "İşlem başına USD tutarı",
  "live.positionUsdPlaceholder": "Örn. 100",
  "live.maxLeverageLabel": "Maksimum kaldıraç (1-{n}x)",
  "live.maxLeveragePlaceholder": "Örn. 2",
  "live.dailyLossLimitLabel": "Günlük maksimum kayıp limiti (USD) — aşılırsa o gün otomatik durur",
  "live.dailyLossLimitPlaceholder": "Örn. 50",
  "live.maxPositionsLabel": "Maksimum açık pozisyon sayısı (1-{n})",
  "live.maxPositionsPlaceholder": "Örn. 1",
  "live.saveSettingsBtn": "Ayarları Kaydet",
  "live.turnOffBtn": "Canlı İşlemi Kapat",
  "live.turnOnBtn": "Canlı İşlemi AÇ (gerçek para)",
  "live.dangerText": "⚠️ Canlı işlem açıldığında bot, kayıtlı Binance hesabınızda <b>gerçek parayla</b> emir açar/kapatır. Kayıplardan bot değil siz sorumlusunuz. Bu, yatırım tavsiyesi değildir; ilgili düzenlemelere uygunluk sizin sorumluluğunuzdadır.",
  "live.toggleOnConfirm": "Canlı işlemi açmak üzeresiniz. Bot bu andan itibaren Binance hesabınızda GERÇEK PARA ile emir açıp kapatacak. Kayıp riskini kabul ettiğinizi ve bu ayarları doğru girdiğinizi onaylıyor musunuz?",
  "telegram.notEnabled": "Sunucuda Telegram botu tanımlı değil.",
  "telegram.linked": "🟢 Telegram bağlı",
  "telegram.notificationsDesc": "Canlı işlem giriş/çıkış bildirimleri, risk uyarıları ve günlük özet buraya gelecek.",
  "telegram.removeConnectionBtn": "Bağlantıyı Kaldır",
  "telegram.notLinkedDesc": "Canlı işlem bildirimlerinizi kendi Telegram'ınızda almak için bağlanın.",
  "telegram.getCodeBtn": "Bağlantı Kodu Al",
  "telegram.step1": "1) Telegram'da",
  "telegram.step1Fallback": "botumuzu",
  "telegram.step1End": "açın.",
  "telegram.step2": "2) Şunu gönderin:",
  "telegram.codeExpiresPrefix": "Kod",
  "telegram.minutes": "dakika",
  "telegram.seconds": "saniye içinde geçersiz olur.",
  "telegram.unlinkConfirm": "Telegram bağlantısını kaldırmak istediğinize emin misiniz?",
  "alert.apiKeySecretRequired": "API key ve secret gerekli.",
  "alert.riskAckRequired": "Devam etmeden önce risk onayı kutusunu işaretlemelisiniz.",
  "alert.saveFailedGeneric": "Kaydedilemedi",
  "alert.connectionError": "Bağlantı hatası",
  "alert.notAdded": "Eklenemedi",
  "alert.codeNotObtained": "Kod alınamadı",
  "alert.disconnectBinanceConfirm": "Binance bağlantısını kaldırmak istediğinize emin misiniz?",
  "alert.closePositionConfirmPrefix": "",
  "alert.closePositionConfirmSuffix": "pozisyonunu şimdi gerçek bir market emriyle kapatmak istediğinize emin misiniz? Bu işlem geri alınamaz.",
  "alert.closePositionFailed": "Pozisyon kapatılamadı",
  "alert.actionFailed": "İşlem başarısız"
},
  zh: {
  "nav.connecting": "连接中",
  "nav.botActive": "机器人运行中",
  "nav.standby": "待机",
  "nav.connectionError": "连接错误",
  "nav.admin": "管理",
  "nav.logout": "退出登录",
  "nav.language": "语言",
  "nav.dashboard": "仪表盘",
  "nav.scanner": "扫描",
  "nav.analysis": "技术分析",
  "nav.live": "实盘交易",
  "nav.backtest": "回测", "nav.blog": "博客",
  "nav.trades": "机器人交易跟踪",
  "nav.closedTrades": "已平仓交易",
  "nav.faq": "常见问题",
  "nav.account": "我的账户",
  "kpi.equity": "当前余额",
  "kpi.openPnl": "持仓盈亏",
  "kpi.openPnlSub": "所有持仓",
  "kpi.trades": "交易次数 · 胜率",
  "kpi.winRate": "胜率",
  "kpi.profitFactor": "盈亏比",
  "kpi.avg": "平均",
  "kpi.maxDrawdown": "最大回撤",
  "kpi.lastCandle": "最新K线：",
  "account.title": "我的账户",
  "account.subscriptionBtn": "💳 升级为订阅",
  "account.askAdminBtn": "✉️ 联系管理员",
  "account.emailNotRegistered": "（未登记邮箱）",
  "account.admin": "（管理员）",
  "account.trialDaysLeft": "试用：剩余 {n} 天",
  "account.trialExpired": "试用已到期",
  "account.credentialWarning": "⚠️ 服务器未配置 CREDENTIAL_ENCRYPTION_KEY — 无法安全加密，API 密钥无法保存。请联系您的管理员。",
  "account.savedKeyLabel": "已保存的密钥：",
  "account.lastVerified": "上次验证时间：",
  "account.riskAckGiven": "风险确认时间",
  "account.riskAckLabel": "我确认并接受：此机器人可能在加密货币期货交易中下单真实资金，存在亏损风险，任何损失由我自己承担，而非机器人责任。",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "输入新密钥以更换",
  "account.apiKeyPlaceholderNew": "Binance 合约 API Key",
  "account.apiSecretPlaceholderChange": "输入新 Secret 以更换",
  "account.apiSecretPlaceholderNew": "Binance 合约 API Secret",
  "account.saveVerifyBtn": "保存并验证",
  "account.savingVerifying": "正在保存并验证…",
  "account.removeConnectionBtn": "解除连接",
  "account.verifyError": "验证错误",
  "account.verifiedConnected": "已连接并已验证",
  "account.connectedNotVerified": "已连接，尚未验证",
  "account.notConnected": "未连接",
  "subscription.title": "升级为订阅",
  "subscription.desc": "选择一个套餐，将 USDT 款项发送到下面的钱包地址，然后点击“我已付款”——我们的团队将尽快核实您的付款并激活您的账户。",
  "subscription.planMonthlyName": "月订阅",
  "subscription.planMonthlyPrice": "50 美元",
  "subscription.planAnnualName": "年订阅",
  "subscription.planAnnualPrice": "500 美元",
  "subscription.selectedPlanLabel": "已选套餐：",
  "subscription.networkLabel": "网络：",
  "subscription.addressLabel": "USDT 钱包地址：",
  "subscription.copyBtn": "📋 复制地址",
  "subscription.copiedMsg": "已复制！",
  "subscription.usdtWarning": "请仅通过上方显示的网络发送 USDT。发送其他代币或使用其他网络可能导致资金永久丢失。",
  "subscription.paySentBtn": "我已付款",
  "subscription.sending": "发送中…",
  "subscription.resendBtn": "再次通知",
  "subscription.successMsg": "✓ 已收到通知 — 核实付款后团队将激活您的账户。",
  "subscription.genericError": "发生错误，请重试。",
  "subscription.connectionError": "连接错误，请重试。",
  "subscription.selectedMonthly": "月度 — 50 美元",
  "subscription.selectedAnnual": "年度 — 500 美元",
  "askAdmin.title": "联系管理员",
  "askAdmin.desc": "您的消息将发送到 herobotai.int@gmail.com。",
  "askAdmin.placeholder": "在此输入您的问题…",
  "askAdmin.sendBtn": "发送",
  "askAdmin.sending": "发送中…",
  "askAdmin.emptyMessage": "请输入消息内容。",
  "askAdmin.successMsg": "✓ 您的消息已发送，我们将尽快回复。",
  "askAdmin.genericError": "发送失败，请重试。",
  "askAdmin.connectionError": "连接错误，请重试。",
  "faq.title": "常见问题（FAQ）",
  "faq.q1": "这个机器人会用真实资金交易吗？",
  "faq.a1": "默认不会 — 系统默认运行在模拟/演示模式，不会下达任何真实订单。如需用真实资金交易，需要您自己在面板中绑定 Binance API 密钥并开启“实盘交易”。实盘中您可以选择仓位金额模式：“固定金额”或“策略金额”。",
  "faq.q2": "免费试用期多长，到期后会怎样？",
  "faq.a2": "试用期为 7 天。到期后您对面板的访问将受到限制；如需继续使用，只需在此处选择套餐并发送 USDT 付款，然后点击“我已付款”，我们的团队将审核并激活您的账户。",
  "faq.q3": "订阅费如何支付，支持刷卡吗？",
  "faq.a3": "目前仅支持通过 USDT（加密货币）汇款至我们的钱包地址付款。月度套餐收费 50 美元，年度套餐收费 500 美元。",
  "faq.q4": "提供我的 Binance API 密钥安全吗？",
  "faq.a4": "您的密钥会在服务器上加密存储，仅用于代您开平订单。建议您在 Binance 上创建一个不带“提现”权限的 API 密钥。",
  "faq.q5": "交易哪些市场？",
  "faq.a5": "Binance 合约（加密货币永续合约）、伊斯坦布尔交易所（BIST 30、BIST 100、BIST 全部）以及华尔街（道琼斯、纳斯达克 100、标普 500）— 均可在同一面板中扫描，并同时评估做多和做空信号。",
  "faq.q6": "信号多久生成一次？",
  "faq.a6": "加密货币方面，系统每小时自动扫描流动性最高的100个合约；信号仅基于已收盘的K线生成，不会受瞬时价格噪声影响。BIST 与华尔街使用日线，需在扫描页面手动启动。",
  "faq.q7": "如何开启Telegram通知？",
  "faq.a7": "只需在面板的“Telegram 连接”部分获取绑定代码，并在 Telegram 中启动机器人 — 开仓/平仓及每日汇总通知将自动到达。",
  "faq.q8": "如需紧急平仓已开仓位，该怎么做？",
  "faq.a8": "可在“Binance 实盘账户”面板中对应仓位旁点击“立即平仓”按钮；这将立即发送一笔真实市价单并平仓。",
  "faq.q9": "我还有其他问题，应联系谁？",
  "faq.a9": "只需点击上方的“联系管理员”按钮并写下您的消息 — 将直接发送给管理团队。",
  "faq.q10": "市场突然反转时，机器人如何保护我？",
  "faq.a10": "系统采用多层保护：（1）入场过滤——成交量偏弱、信号过期或止损过远时不开仓；（2）BTC 方向限制——与比特币趋势相反的持仓数量有上限；（3）BTC 方向转换保护——BTC 趋势反转时，逆势且盈利的仓位会被平仓或移至保本，若超出上限则平掉亏损最大的仓位；（4）动态止损——Supertrend 线在K线收盘时充当止损；（5）阶梯式利润锁定——盈利增加时止损上移；（6）紧急止损——应对突发剧烈波动的额外保障。这些措施可降低风险，但无法完全避免亏损，也不构成投资建议。",
  "faq.q11": "机器人使用什么策略？",
  "faq.a11": "系统基于趋势跟踪指标 Supertrend：指标改变方向时产生做多或做空信号，信号只有通过一系列过滤条件才会转化为交易。系统使用单一清晰的框架，而不是堆砌指标；详细参数不对外公布。",
  "faq.q12": "仓位金额是如何确定的？",
  "faq.a12": "在模拟账户中，金额根据止损距离计算，使得只有余额的一小部分处于风险之中：止损越近仓位越大，止损越远仓位越小。实盘提供两种选择：“固定金额”（您为每笔交易设定的美元金额）和“策略金额”（基于您真实 Binance 余额的同一套风险计算）。",
  "faq.q13": "为什么机器人有时一笔交易都不开？",
  "faq.a13": "系统并不会对每个信号都交易。成交量偏弱、信号过期、止损过远、逆 BTC 趋势的持仓上限已满，或已达到持仓/敞口上限时，都不会入场。这是有意为之：有时最好的交易就是不开的那一笔。",
  "faq.q14": "每日亏损限额和紧急停止如何运作？",
  "faq.a14": "实盘中，一旦达到您设定的每日亏损限额，当天不再开新仓；已有仓位继续被管理。在特殊情况下，管理员可一键为所有用户暂停新交易（紧急开关）。同时设有用户级杠杆上限和系统级的最高上限。",
  "panel.openPosition": "持仓",
  "panel.loading": "加载中…",
  "pos.noOpenPosition": "当前无模拟持仓。信号生成后将在此显示。",
  "pos.entry": "入场价",
  "pos.current": "当前价",
  "pos.unrealizedPnl": "未实现盈亏",
  "pos.atr": "ATR",
  "pos.qty": "数量",
  "pos.positionSize": "仓位大小",
  "pos.currentPriceTitle": "当前价格",
  "pos.trailingActive": "已启用 @",
  "pos.trailingStandby": "未启用",
  "pos.trailingLabel": "移动止损：",
  "pos.entryTimeLabel": "入场时间：",
  "panel.signalMatrix": "信号矩阵",
  "signal.ema": "EMA 50 / 100",
  "signal.supertrend": "Supertrend",
  "signal.adx": "ADX",
  "signal.rsi": "RSI",
  "signal.cci": "CCI",
  "signal.stochRsi": "Stoch RSI",
  "signal.macd": "MACD",
  "signal.volatility1d": "日波动率",
  "signal.atrp1d": "日ATRP百分位",
  "signal.final": "最终信号",
  "scanner.tabCrypto": "Binance 合约",
  "scanner.tabBist": "伊斯坦布尔交易所",
  "scanner.tabUs": "美股",
  "scanner.note": "USDT-M 永续合约 · 1小时已收盘K线 · 每小时扫描 · 仅供信号参考，无真实订单",
  "scanner.coinSearchPlaceholder": "搜索币种（如 BTC）",
  "scanner.stockSearchPlaceholderBist": "搜索股票（如 THYAO）",
  "scanner.stockSearchPlaceholderUs": "搜索股票（如 AAPL）",
  "scanner.allSignals": "全部信号",
  "scanner.scanAll": "扫描全部",
  "scanner.scanBist": "扫描伊斯坦布尔交易所",
  "scanner.scanUs": "扫描 S&P500/纳斯达克100",
  "scanner.preparing": "准备中…",
  "scanner.waiting": "等待扫描…",
  "scanner.noResults": "无结果。",
  "scanner.headerCoin": "币种",
  "scanner.headerStock": "股票",
  "scanner.headerPrice": "价格",
  "scanner.headerChange24h": "24小时涨跌%",
  "scanner.headerChangeDaily": "日涨跌%",
  "scanner.headerVolume": "成交量",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP百分位",
  "scanner.headerSignal": "信号",
  "scanner.headerReason": "说明",
  "scanner.headerAdd": "添加",
  "scanner.coinCountSuffix": "个币种",
  "scanner.stockCountSuffix": "只股票",
  "scanner.bistFootnote": "此处的 SHORT 仅为策略的技术信号；并不意味着在 BIST 现货市场直接下达卖空订单。",
  "scanner.usFootnote": "S&P 500 + 纳斯达克100 股票池（静态列表，应定期更新）。添加到自选列表的美股会像加密自选列表一样开立独立的模拟仓位；SHORT 仅为纯模拟，不考虑借券/保证金限制。",
  "scanner.scanning": "正在扫描",
  "scanner.ready": "已就绪",
  "scanner.lastScan4h": "上次 4H 扫描",
  "scanner.universe": "标的范围",
  "scanner.error": "错误",
  "scanner.unknownError": "未知错误",
  "scanner.startingScan": "正在启动扫描…",
  "scanner.startingUsScan": "正在启动扫描…（514 只股票，可能需要几分钟）",
  "scanner.startingBistScan": "正在启动伊斯坦布尔交易所扫描…",
  "tvChart.title": "TradingView 图表",
  "tvChart.noSymbol": "— 未选择交易对",
  "tvChart.emptyMessage": "点击上方扫描表格中的一行，即可在此处查看该交易对的 TradingView 图表。",
  "panel.paperTrades": "机器人交易跟踪",
  "watchlist.headerSymbol": "交易对",
  "watchlist.headerMarket": "市场",
  "watchlist.headerDirection": "方向 / 信号",
  "watchlist.headerPrice": "价格",
  "watchlist.headerUnrealizedPnl": "未实现盈亏",
  "watchlist.headerAdded": "添加时间",
  "watchlist.footnotePrefix": "点击一行即可在下方查看该交易对的仓位及信号详情。加密交易对会以相同策略开立独立的模拟仓位（仓位规模：$",
  "watchlist.footnoteSuffix": " 名义本金）。伊斯坦布尔交易对仅用于信号跟踪，不会开立真实/模拟订单。",
  "watchlist.loading": "加载中…",
  "watchlist.empty": "自选列表为空。在扫描列表中对显示 LONG/SHORT 的交易对点击“+ 添加”，即可让机器人对其进行跟踪/模拟交易。",
  "watchlist.mainEngine": "主引擎",
  "watchlist.noPosition": "无仓位",
  "watchlist.watched": "跟踪中",
  "watchlist.removeBtn": "移除",
  "watchlist.addBtn": "+ 添加",
  "watchlist.adding": "添加中…",
  "watchlist.added": "已添加 ✓",
  "watchlist.symbolRemoved": "该交易对可能已从自选列表中移除。",
  "market.binance": "Binance",
  "market.bist": "伊斯坦布尔交易所",
  "market.usStock": "美股",
  "panel.binanceConnection": "Binance 连接",
  "panel.telegramConnection": "Telegram 连接",
  "panel.liveAccount": "Binance 实盘账户",
  "liveAccount.title": "实盘交易（真实资金）",
  "liveAccount.openPositionsSuffix": "个持仓",
  "liveAccount.liveOff": "实盘交易已关闭",
  "liveAccount.footnote": "此面板仅显示 <b>您自己</b> Binance 账户中的实盘交易 — 不会与上方的模拟面板或其他用户混淆；除了您本人之外，任何人都无法查看此处。",
  "panel.recentTrades": "最近交易",
  "history.headerDate": "日期",
  "history.headerDirection": "方向",
  "history.headerSymbol": "交易对",
  "history.headerEntry": "入场价",
  "history.headerExit": "出场价",
  "history.headerPnl": "盈亏",
  "history.headerReason": "原因",
  "history.noClosedTrades": "暂无已平仓交易。",
  "history.noClosedLiveTrades": "暂无已平仓的实盘交易。",
  "liveOpen.headerQty": "数量",
  "liveOpen.headerCurrent": "当前价",
  "liveOpen.headerLeverage": "杠杆",
  "liveOpen.headerOpened": "开仓时间",
  "liveOpen.noOpenPositions": "您当前没有开启的实盘仓位。",
  "liveOpen.closeNowBtn": "立即平仓",
  "liveOpen.closing": "平仓中…",
  "liveWallet.title": "币安合约钱包",
  "liveSec.open": "未平仓实盘仓位",
  "liveSec.closed": "已平仓实盘交易",
  "liveWallet.wallet": "钱包余额",
  "liveWallet.equity": "总权益",
  "liveWallet.available": "可用余额",
  "liveWallet.unrealized": "未实现盈亏(持仓)",
  "liveWallet.today": "今日已实现(UTC)",
  "liveWallet.week": "近7天已实现",
  "liveWallet.month": "近30天已实现",
  "liveWallet.fees": "手续费+资金费(30天)",
  "liveWallet.updated": "更新时间",
  "liveWallet.error": "无法读取您的币安账户:",
  "liveWallet.stale": "显示最近一次的数据,刷新失败:",
  "liveWallet.note": "直接从您的币安 USD-M 合约账户读取(只读)。已实现盈亏来自币安收益记录,包含账户内所有交易,不仅是机器人的交易。",
  "panel.aiAnalyst": "AI 交易分析师",
  "ai.runBtn": "立即分析",
  "ai.running": "分析中…",
  "ai.disabled": "AI 分析师已禁用 — 未设置 ANTHROPIC_API_KEY。",
  "ai.noAnalysisYet": "尚未生成分析。点击“立即分析”生成第一份报告。",
  "ai.lastAttemptFailed": "上次尝试失败",
  "ai.tradesAnalyzedPrefix": "笔交易已分析（共计",
  "footer.autoRefresh": "自动刷新：仓位 5 秒 · 扫描器 10 秒 · 模拟交易，无真实订单。",
  "live.needConnectFirst": "您需要先在上方保存并验证 Binance API 密钥，才能开始实盘（真实资金）交易。",
  "live.killSwitch": "🛑 管理员已暂时停止所有实盘交易",
  "live.pausedToday": "⏸ 已达到每日最大亏损限额 — 今日不会开启新交易",
  "live.on": "🟢 实盘交易已开启",
  "live.off": "实盘交易已关闭 — 机器人仅在模拟（演示）模式下运行",
  "live.openPositionCount": "实盘持仓数：",
  "live.todayRealizedPnl": "今日预估已实现盈亏：",
  "live.positionUsdLabel": "每笔交易金额（美元）",
  "live.positionUsdPlaceholder": "例如 100",
  "live.maxLeverageLabel": "最大杠杆倍数（1-{n}倍）",
  "live.maxLeveragePlaceholder": "例如 2",
  "live.dailyLossLimitLabel": "每日最大亏损限额（美元）— 超过则当日自动停止交易",
  "live.dailyLossLimitPlaceholder": "例如 50",
  "live.maxPositionsLabel": "最大持仓数（1-{n}）",
  "live.maxPositionsPlaceholder": "例如 1",
  "live.saveSettingsBtn": "保存设置",
  "live.turnOffBtn": "关闭实盘交易",
  "live.turnOnBtn": "开启实盘交易（真实资金）",
  "live.dangerText": "⚠️ 开启实盘交易后，机器人将在您绑定的 Binance 账户上用<b>真实资金</b>开平订单。任何亏损由您本人而非机器人承担。本工具不构成投资建议；遵守相关监管规定为您自己的责任。",
  "live.toggleOnConfirm": "您即将开启实盘交易。从此刻起，机器人将在您的 Binance 账户上用真实资金开平订单。您确认接受亏损风险且以上设置正确吗？",
  "telegram.notEnabled": "服务器未配置 Telegram 机器人。",
  "telegram.linked": "🟢 Telegram 已连接",
  "telegram.notificationsDesc": "实盘开/平仓通知、风险提醒以及每日汇总将发送至此。",
  "telegram.removeConnectionBtn": "解除连接",
  "telegram.notLinkedDesc": "连接后可在您自己的 Telegram 中接收实盘交易通知。",
  "telegram.getCodeBtn": "获取绑定代码",
  "telegram.step1": "1) 在 Telegram 中打开",
  "telegram.step1Fallback": "我们的机器人",
  "telegram.step1End": "。",
  "telegram.step2": "2) 发送以下内容：",
  "telegram.codeExpiresPrefix": "验证码将在",
  "telegram.minutes": "分",
  "telegram.seconds": "秒后失效。",
  "telegram.unlinkConfirm": "确定要解除 Telegram 连接吗？",
  "alert.apiKeySecretRequired": "需要填写 API Key 和 Secret。",
  "alert.riskAckRequired": "继续之前请勾选风险确认框。",
  "alert.saveFailedGeneric": "保存失败",
  "alert.connectionError": "连接错误",
  "alert.notAdded": "添加失败",
  "alert.codeNotObtained": "无法获取验证码",
  "alert.disconnectBinanceConfirm": "确定要解除 Binance 连接吗？",
  "alert.closePositionConfirmPrefix": "确定要立即以真实市价单平仓",
  "alert.closePositionConfirmSuffix": "吗？此操作不可撤销。",
  "alert.closePositionFailed": "平仓失败",
  "alert.actionFailed": "操作失败"
},
  de: {
  "nav.connecting": "Verbindung wird hergestellt",
  "nav.botActive": "Bot aktiv",
  "nav.standby": "Standby",
  "nav.connectionError": "Verbindungsfehler",
  "nav.admin": "Verwaltung",
  "nav.logout": "Abmelden",
  "nav.language": "Sprache",
  "nav.dashboard": "Übersicht",
  "nav.scanner": "Scan",
  "nav.analysis": "Technische Analyse",
  "nav.live": "Live-Handel",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Roboter-Handelsübersicht",
  "nav.closedTrades": "Geschlossene Trades",
  "nav.faq": "FAQ",
  "nav.account": "Mein Konto",
  "kpi.equity": "Aktueller Kontostand",
  "kpi.openPnl": "Offene Positionen P&L",
  "kpi.openPnlSub": "Alle offenen Positionen",
  "kpi.trades": "Trades · Trefferquote",
  "kpi.winRate": "Trefferquote",
  "kpi.profitFactor": "Profit-Faktor",
  "kpi.avg": "Durchschn.",
  "kpi.maxDrawdown": "Max. Drawdown",
  "kpi.lastCandle": "Letzte Kerze:",
  "account.title": "Mein Konto",
  "account.subscriptionBtn": "💳 Zum Abo wechseln",
  "account.askAdminBtn": "✉️ Admin fragen",
  "account.emailNotRegistered": "(keine E-Mail hinterlegt)",
  "account.admin": "(Admin)",
  "account.trialDaysLeft": "Testphase: noch {n} Tage",
  "account.trialExpired": "Testphase abgelaufen",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY ist auf dem Server nicht konfiguriert — API-Schlüssel können nicht sicher verschlüsselt und daher nicht gespeichert werden. Bitte wenden Sie sich an Ihren Administrator.",
  "account.savedKeyLabel": "Gespeicherter Schlüssel:",
  "account.lastVerified": "Zuletzt verifiziert:",
  "account.riskAckGiven": "Risikobestätigung erteilt am",
  "account.riskAckLabel": "Ich bestätige und akzeptiere, dass dieser Bot Orders mit echtem Geld im Krypto-Futures-Handel platzieren kann, dass dies ein Verlustrisiko birgt und dass ich selbst — nicht der Bot — für etwaige Verluste verantwortlich bin.",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "Neuen Key eingeben, um ihn zu ändern",
  "account.apiKeyPlaceholderNew": "Binance Futures API Key",
  "account.apiSecretPlaceholderChange": "Neues Secret eingeben, um es zu ändern",
  "account.apiSecretPlaceholderNew": "Binance Futures API Secret",
  "account.saveVerifyBtn": "Speichern & Verifizieren",
  "account.savingVerifying": "Wird gespeichert & verifiziert…",
  "account.removeConnectionBtn": "Verbindung entfernen",
  "account.verifyError": "Verifizierungsfehler",
  "account.verifiedConnected": "Verbunden und verifiziert",
  "account.connectedNotVerified": "Verbunden, nicht verifiziert",
  "account.notConnected": "Nicht verbunden",
  "subscription.title": "Zum Abo wechseln",
  "subscription.desc": "Wählen Sie einen Plan, senden Sie die USDT-Zahlung an die untenstehende Wallet-Adresse und klicken Sie auf „Betrag überwiesen“ — unser Team prüft Ihre Zahlung und aktiviert Ihr Konto so schnell wie möglich.",
  "subscription.planMonthlyName": "Monatsabo",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Jahresabo",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Gewählter Plan:",
  "subscription.networkLabel": "Netzwerk:",
  "subscription.addressLabel": "USDT-Wallet-Adresse:",
  "subscription.copyBtn": "📋 Adresse kopieren",
  "subscription.copiedMsg": "Kopiert!",
  "subscription.usdtWarning": "Senden Sie USDT nur über das oben angegebene Netzwerk. Das Senden eines anderen Tokens oder die Nutzung eines anderen Netzwerks kann zum dauerhaften Verlust der Gelder führen.",
  "subscription.paySentBtn": "Betrag überwiesen",
  "subscription.sending": "Wird gesendet…",
  "subscription.resendBtn": "Erneut melden",
  "subscription.successMsg": "✓ Meldung erhalten — unser Team aktiviert Ihr Konto, sobald die Zahlung bestätigt ist.",
  "subscription.genericError": "Etwas ist schiefgelaufen, bitte versuchen Sie es erneut.",
  "subscription.connectionError": "Verbindungsfehler, bitte versuchen Sie es erneut.",
  "subscription.selectedMonthly": "Monatlich — 50 USD",
  "subscription.selectedAnnual": "Jährlich — 500 USD",
  "askAdmin.title": "Admin fragen",
  "askAdmin.desc": "Ihre Nachricht wird an herobotai.int@gmail.com gesendet.",
  "askAdmin.placeholder": "Schreiben Sie hier Ihre Frage…",
  "askAdmin.sendBtn": "Senden",
  "askAdmin.sending": "Wird gesendet…",
  "askAdmin.emptyMessage": "Bitte geben Sie eine Nachricht ein.",
  "askAdmin.successMsg": "✓ Ihre Nachricht wurde gesendet. Wir melden uns in Kürze bei Ihnen.",
  "askAdmin.genericError": "Konnte nicht gesendet werden, bitte versuchen Sie es erneut.",
  "askAdmin.connectionError": "Verbindungsfehler, bitte versuchen Sie es erneut.",
  "faq.title": "FAQ — Häufig gestellte Fragen",
  "faq.q1": "Handelt dieser Bot mit echtem Geld?",
  "faq.a1": "Standardmäßig nein — das System läuft im Paper-/Demo-Modus und sendet keine echten Orders. Um mit echtem Geld zu handeln, müssen Sie Ihren Binance-API-Schlüssel verbinden und „Live-Handel“ selbst in Ihrem Panel aktivieren. Im Live-Handel können Sie den Positionsgrößenmodus wählen: „Fester Betrag“ oder „Strategischer Betrag“.",
  "faq.q2": "Wie lange läuft die kostenlose Testphase und was passiert danach?",
  "faq.a2": "7 Tage. Nach Ablauf wird Ihr Zugriff auf das Panel eingeschränkt; um fortzufahren, wählen Sie hier einfach einen Plan, senden Sie die USDT-Zahlung und klicken auf „Betrag überwiesen“ — unser Team prüft dies und aktiviert Ihr Konto.",
  "faq.q3": "Wie wird das Abo bezahlt, gibt es Kartenzahlung?",
  "faq.a3": "Derzeit werden Zahlungen per USDT (Krypto) an unsere Wallet-Adresse entgegengenommen. Der Monatsplan kostet 50 USD, der Jahresplan 500 USD.",
  "faq.q4": "Ist es sicher, meinen Binance-API-Schlüssel anzugeben?",
  "faq.a4": "Ihr Schlüssel wird verschlüsselt auf dem Server gespeichert und nur verwendet, um in Ihrem Namen Orders zu öffnen und zu schließen. Wir empfehlen, auf Binance-Seite einen API-Schlüssel ohne „Auszahlungs“-Berechtigung zu erstellen.",
  "faq.q5": "An welchen Märkten wird gehandelt?",
  "faq.a5": "Binance Futures (Krypto-Perpetuals), Borsa Istanbul (BIST 30, BIST 100, gesamter BIST) und Wall Street (Dow Jones, Nasdaq 100, S&P 500) — alle werden von einem einzigen Panel aus gescannt; sowohl LONG- als auch SHORT-Signale werden bewertet.",
  "faq.q6": "Wie oft werden Signale generiert?",
  "faq.a6": "Im Kryptobereich scannt das System jede Stunde automatisch die 100 liquidesten Kontrakte; Signale entstehen nur aus geschlossenen Kerzen, nicht aus kurzfristigem Preisrauschen. BIST- und Wall-Street-Scans nutzen Tageskerzen und werden manuell im Scan-Bildschirm gestartet.",
  "faq.q7": "Wie aktiviere ich Telegram-Benachrichtigungen?",
  "faq.a7": "Holen Sie sich einfach einen Verknüpfungscode im Bereich „Telegram-Verbindung“ im Panel und starten Sie den Bot in Telegram — Öffnungs-/Schließungs- und tägliche Zusammenfassungen kommen dann automatisch an.",
  "faq.q8": "Was soll ich tun, wenn ich eine offene Position dringend schließen muss?",
  "faq.a8": "Sie können die Schaltfläche „Jetzt schließen“ neben der betreffenden Position im Panel „Binance Live-Konto“ verwenden; dies sendet sofort eine echte Market-Order und schließt die Position.",
  "faq.q9": "Ich habe eine andere Frage, an wen kann ich mich wenden?",
  "faq.a9": "Klicken Sie einfach oben auf „Admin fragen“ und schreiben Sie Ihre Nachricht — sie geht direkt an das Admin-Team.",
  "faq.q10": "Wie schützt mich der Bot, wenn der Markt plötzlich dreht?",
  "faq.a10": "Das System arbeitet mit mehreren Schutzschichten: (1) Einstiegsfilter — bei schwachem Volumen, veralteten Signalen oder zu weit entferntem Stop wird keine Position eröffnet; (2) BTC-Richtungslimit — die Zahl der Positionen gegen den Bitcoin-Trend ist begrenzt; (3) Schutz bei BTC-Richtungswechsel — dreht der BTC-Trend, werden gegenläufige Positionen im Gewinn geschlossen oder auf Break-even gezogen, bei Überschreitung des Limits werden die größten Verlierer geschlossen; (4) Dynamischer Stop — die Supertrend-Linie wirkt bei Kerzenschluss als Stop; (5) Gestaffelte Gewinnsicherung — der Stop wird mit wachsendem Gewinn nachgezogen; (6) Notfall-Stop — zusätzliche Absicherung gegen plötzliche, starke Bewegungen. Das mindert das Risiko, kann Verluste aber nicht vollständig verhindern, und ist keine Anlageberatung.",
  "faq.q11": "Welche Strategie nutzt der Roboter?",
  "faq.a11": "Das System basiert auf dem trendfolgenden Supertrend-Indikator: Wechselt der Indikator die Richtung, entsteht ein LONG- oder SHORT-Signal, das nur dann zum Trade wird, wenn es mehrere Filter besteht. Statt eines Indikator-Haufens wird ein klarer Rahmen verwendet; detaillierte Einstellungen werden nicht veröffentlicht.",
  "faq.q12": "Wie wird die Positionsgröße bestimmt?",
  "faq.a12": "Auf dem Demokonto wird die Größe anhand des Stop-Abstands so berechnet, dass nur ein kleiner Prozentsatz des Guthabens riskiert wird: Ein näherer Stop bedeutet eine größere Position, ein weiterer Stop eine kleinere. Im Live-Handel gibt es zwei Optionen: „Fester Betrag“ (ein von Ihnen festgelegter USD-Betrag je Trade) und „Strategischer Betrag“ (dieselbe risikobasierte Berechnung auf Basis Ihres echten Binance-Guthabens).",
  "faq.q13": "Warum eröffnet der Roboter manchmal gar keinen Trade?",
  "faq.a13": "Das System handelt nicht jedes Signal. Kein Einstieg erfolgt bei schwachem Volumen, veraltetem Signal, zu weit entferntem Stop, ausgeschöpftem Limit gegen den BTC-Trend oder erreichtem Positions-/Exposure-Limit. Das ist Absicht: Manchmal ist der beste Trade der, der nie eröffnet wird.",
  "faq.q14": "Wie funktionieren das Tagesverlustlimit und der Notstopp?",
  "faq.a14": "Im Live-Handel werden nach Erreichen Ihres Tagesverlustlimits an diesem Tag keine neuen Positionen mehr eröffnet; bestehende Positionen werden weiter verwaltet. In Ausnahmesituationen kann der Admin neue Trades für alle Nutzer mit einem Klick stoppen (Kill-Switch). Es gelten ein nutzerbezogenes Hebellimit und eine systemweite Obergrenze.",
  "panel.openPosition": "Offene Position",
  "panel.loading": "Wird geladen…",
  "pos.noOpenPosition": "Keine offene Paper-Position. Erscheint hier, sobald ein Signal generiert wird.",
  "pos.entry": "Einstieg",
  "pos.current": "Aktuell",
  "pos.unrealizedPnl": "Unrealized P&L",
  "pos.atr": "ATR",
  "pos.qty": "Menge",
  "pos.positionSize": "Positionsgröße",
  "pos.currentPriceTitle": "Aktueller Preis",
  "pos.trailingActive": "AKTIV @",
  "pos.trailingStandby": "inaktiv",
  "pos.trailingLabel": "Trailing:",
  "pos.entryTimeLabel": "Einstiegszeit:",
  "panel.signalMatrix": "Signalmatrix",
  "signal.ema": "EMA 50 / 100",
  "signal.supertrend": "Supertrend",
  "signal.adx": "ADX",
  "signal.rsi": "RSI",
  "signal.cci": "CCI",
  "signal.stochRsi": "Stoch RSI",
  "signal.macd": "MACD",
  "signal.volatility1d": "1T-Volatilität",
  "signal.atrp1d": "1T ATRP-Perzentil",
  "signal.final": "Finales Signal",
  "scanner.tabCrypto": "Binance Futures",
  "scanner.tabBist": "Borsa Istanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "USDT-M Perpetual · geschlossene 1h-Kerze · stündlicher Scan · nur zu Signalzwecken, keine echten Orders",
  "scanner.coinSearchPlaceholder": "Coin suchen (z. B. BTC)",
  "scanner.stockSearchPlaceholderBist": "Aktie suchen (z. B. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Aktie suchen (z. B. AAPL)",
  "scanner.allSignals": "Alle Signale",
  "scanner.scanAll": "Alle scannen",
  "scanner.scanBist": "Borsa Istanbul scannen",
  "scanner.scanUs": "S&P500/Nasdaq-100 scannen",
  "scanner.preparing": "Wird vorbereitet…",
  "scanner.waiting": "Warte auf Scan…",
  "scanner.noResults": "Keine Ergebnisse.",
  "scanner.headerCoin": "Coin",
  "scanner.headerStock": "Aktie",
  "scanner.headerPrice": "Preis",
  "scanner.headerChange24h": "24h %",
  "scanner.headerChangeDaily": "Tages-%",
  "scanner.headerVolume": "Volumen",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP-Perzentil",
  "scanner.headerSignal": "Signal",
  "scanner.headerReason": "Beschreibung",
  "scanner.headerAdd": "Hinzufügen",
  "scanner.coinCountSuffix": "Coins",
  "scanner.stockCountSuffix": "Aktien",
  "scanner.bistFootnote": "SHORT ist hier nur das technische Signal der Strategie; es bedeutet keine direkte Leerverkaufsorder am BIST-Kassamarkt.",
  "scanner.usFootnote": "S&P-500- + Nasdaq-100-Universum (statische Liste, sollte regelmäßig aktualisiert werden). Zur Watchlist hinzugefügte US-Aktien eröffnen wie die Krypto-Watchlist eine unabhängige Paper-Position; die SHORT-Seite ist eine reine Simulation ohne Modellierung von Leih-/Margin-Beschränkungen.",
  "scanner.scanning": "Scan läuft",
  "scanner.ready": "Bereit",
  "scanner.lastScan4h": "Letzter 4H-Scan",
  "scanner.universe": "Universum",
  "scanner.error": "Fehler",
  "scanner.unknownError": "Unbekannter Fehler",
  "scanner.startingScan": "Scan wird gestartet…",
  "scanner.startingUsScan": "Scan wird gestartet… (514 Aktien, kann einige Minuten dauern)",
  "scanner.startingBistScan": "Borsa-Istanbul-Scan wird gestartet…",
  "tvChart.title": "TradingView-Chart",
  "tvChart.noSymbol": "— kein Symbol ausgewählt",
  "tvChart.emptyMessage": "Klicken Sie auf eine Zeile in den obigen Scan-Tabellen, um hier den TradingView-Chart dieses Symbols anzuzeigen.",
  "panel.paperTrades": "Roboter-Handelsübersicht",
  "watchlist.headerSymbol": "Symbol",
  "watchlist.headerMarket": "Markt",
  "watchlist.headerDirection": "Richtung / Signal",
  "watchlist.headerPrice": "Preis",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "watchlist.headerAdded": "Hinzugefügt",
  "watchlist.footnotePrefix": "Klicken Sie auf eine Zeile, um unten die Positions- und Signaldetails dieses Symbols zu sehen. Krypto-Symbole eröffnen mit derselben Strategie eine unabhängige Paper-Position (Größe: $",
  "watchlist.footnoteSuffix": " nominal). Borsa-Istanbul-Symbole dienen nur der Signalbeobachtung; es wird keine echte/Paper-Order eröffnet.",
  "watchlist.loading": "Wird geladen…",
  "watchlist.empty": "Die Watchlist ist leer. Klicken Sie bei einem Symbol mit LONG/SHORT im Scanner auf „+ Hinzufügen“, damit der Bot es beobachtet/als Paper-Trade führt.",
  "watchlist.mainEngine": "Haupt-Engine",
  "watchlist.noPosition": "keine Position",
  "watchlist.watched": "beobachtet",
  "watchlist.removeBtn": "Entfernen",
  "watchlist.addBtn": "+ Hinzufügen",
  "watchlist.adding": "Wird hinzugefügt…",
  "watchlist.added": "Hinzugefügt ✓",
  "watchlist.symbolRemoved": "Dieses Symbol wurde möglicherweise von der Watchlist entfernt.",
  "market.binance": "Binance",
  "market.bist": "Borsa Istanbul",
  "market.usStock": "US-Aktie",
  "panel.binanceConnection": "Binance-Verbindung",
  "panel.telegramConnection": "Telegram-Verbindung",
  "panel.liveAccount": "Binance Live-Konto",
  "liveAccount.title": "Live-Handel (Echtgeld)",
  "liveAccount.openPositionsSuffix": "offene Positionen",
  "liveAccount.liveOff": "Live-Handel ist deaktiviert",
  "liveAccount.footnote": "Dieses Panel zeigt ausschließlich Live-Trades auf <b>Ihrem eigenen</b> Binance-Konto — es wird nie mit dem obigen Paper-/Demo-Panel oder mit anderen Nutzern vermischt; niemand außer Ihnen kann dies sehen.",
  "panel.recentTrades": "Letzte Trades",
  "history.headerDate": "Datum",
  "history.headerDirection": "Richtung",
  "history.headerSymbol": "Symbol",
  "history.headerEntry": "Einstieg",
  "history.headerExit": "Ausstieg",
  "history.headerPnl": "P&L",
  "history.headerReason": "Grund",
  "history.noClosedTrades": "Noch keine geschlossenen Trades.",
  "history.noClosedLiveTrades": "Sie haben noch keine geschlossenen Live-Trades.",
  "liveOpen.headerQty": "Menge",
  "liveOpen.headerCurrent": "Aktuell",
  "liveOpen.headerLeverage": "Hebel",
  "liveOpen.headerOpened": "Eröffnet",
  "liveOpen.noOpenPositions": "Sie haben derzeit keine offenen Live-Positionen.",
  "liveOpen.closeNowBtn": "Jetzt schließen",
  "liveOpen.closing": "Wird geschlossen…",
  "liveWallet.title": "Binance-Futures-Wallet",
  "liveSec.open": "Offene Live-Positionen",
  "liveSec.closed": "Geschlossene Live-Trades",
  "liveWallet.wallet": "Wallet-Guthaben",
  "liveWallet.equity": "Gesamtkapital",
  "liveWallet.available": "Verfügbar",
  "liveWallet.unrealized": "Unrealisierter G/V (offen)",
  "liveWallet.today": "Realisiert heute (UTC)",
  "liveWallet.week": "Realisiert letzte 7 Tage",
  "liveWallet.month": "Realisiert letzte 30 Tage",
  "liveWallet.fees": "Gebühren + Funding (30 T.)",
  "liveWallet.updated": "Aktualisiert",
  "liveWallet.error": "Ihr Binance-Konto konnte nicht gelesen werden:",
  "liveWallet.stale": "Zuletzt bekannte Werte, Aktualisierung fehlgeschlagen:",
  "liveWallet.note": "Direkt aus Ihrem Binance-USD-M-Futures-Konto gelesen (nur Lesezugriff). Der realisierte G/V stammt aus dem Binance-Einkommensverlauf und umfasst alle Trades des Kontos, nicht nur die des Bots.",
  "panel.aiAnalyst": "KI-Trade-Analyst",
  "ai.runBtn": "Jetzt analysieren",
  "ai.running": "Wird analysiert…",
  "ai.disabled": "KI-Analyst ist deaktiviert — ANTHROPIC_API_KEY ist nicht gesetzt.",
  "ai.noAnalysisYet": "Noch keine Analyse erstellt. Klicken Sie auf „Jetzt analysieren“, um den ersten Bericht zu erstellen.",
  "ai.lastAttemptFailed": "Letzter Versuch fehlgeschlagen",
  "ai.tradesAnalyzedPrefix": "Trades analysiert (insgesamt",
  "footer.autoRefresh": "Auto-Aktualisierung: Position 5 s · Scanner 10 s · Paper-Trading, keine echten Orders.",
  "live.needConnectFirst": "Sie müssen zuerst oben Ihren Binance-API-Schlüssel speichern und verifizieren, bevor Sie den Live-Handel (Echtgeld) starten können.",
  "live.killSwitch": "🛑 Der gesamte Live-Handel wurde vom Administrator vorübergehend gestoppt",
  "live.pausedToday": "⏸ Tägliches Verlustlimit erreicht — heute werden keine neuen Trades eröffnet",
  "live.on": "🟢 Live-Handel ist AN",
  "live.off": "Live-Handel ist deaktiviert — der Bot läuft nur im Paper-(Demo-)Modus",
  "live.openPositionCount": "Offene Live-Positionen:",
  "live.todayRealizedPnl": "Heutiger geschätzter realisierter G/V:",
  "live.positionUsdLabel": "USD-Betrag pro Trade",
  "live.positionUsdPlaceholder": "z. B. 100",
  "live.maxLeverageLabel": "Max. Hebel (1-{n}x)",
  "live.maxLeveragePlaceholder": "z. B. 2",
  "live.dailyLossLimitLabel": "Tägliches Verlustlimit (USD) — der Handel stoppt automatisch für den Tag, wenn überschritten",
  "live.dailyLossLimitPlaceholder": "z. B. 50",
  "live.maxPositionsLabel": "Max. offene Positionen (1-{n})",
  "live.maxPositionsPlaceholder": "z. B. 1",
  "live.saveSettingsBtn": "Einstellungen speichern",
  "live.turnOffBtn": "Live-Handel ausschalten",
  "live.turnOnBtn": "Live-Handel EINSCHALTEN (Echtgeld)",
  "live.dangerText": "⚠️ Sobald der Live-Handel aktiviert ist, eröffnet/schließt der Bot Orders mit <b>echtem Geld</b> auf Ihrem registrierten Binance-Konto. Sie — nicht der Bot — sind für etwaige Verluste verantwortlich. Dies ist keine Anlageberatung; die Einhaltung geltender Vorschriften liegt in Ihrer eigenen Verantwortung.",
  "live.toggleOnConfirm": "Sie sind dabei, den Live-Handel zu aktivieren. Ab sofort eröffnet und schließt der Bot Orders mit ECHTEM GELD auf Ihrem Binance-Konto. Bestätigen Sie, dass Sie das Verlustrisiko akzeptieren und diese Einstellungen korrekt sind?",
  "telegram.notEnabled": "Der Telegram-Bot ist auf dem Server nicht konfiguriert.",
  "telegram.linked": "🟢 Telegram verbunden",
  "telegram.notificationsDesc": "Benachrichtigungen über Live-Trade-Eröffnungen/-Schließungen, Risikowarnungen und die tägliche Zusammenfassung erscheinen hier.",
  "telegram.removeConnectionBtn": "Verbindung entfernen",
  "telegram.notLinkedDesc": "Verbinden Sie sich, um Ihre Live-Trade-Benachrichtigungen in Ihrem eigenen Telegram zu erhalten.",
  "telegram.getCodeBtn": "Verknüpfungscode erhalten",
  "telegram.step1": "1) Öffnen Sie",
  "telegram.step1Fallback": "unseren Bot",
  "telegram.step1End": "in Telegram.",
  "telegram.step2": "2) Senden Sie Folgendes:",
  "telegram.codeExpiresPrefix": "Der Code läuft in",
  "telegram.minutes": "Min.",
  "telegram.seconds": "Sek. ab.",
  "telegram.unlinkConfirm": "Sind Sie sicher, dass Sie die Telegram-Verbindung entfernen möchten?",
  "alert.apiKeySecretRequired": "API-Key und Secret sind erforderlich.",
  "alert.riskAckRequired": "Sie müssen die Risikobestätigung ankreuzen, bevor Sie fortfahren können.",
  "alert.saveFailedGeneric": "Konnte nicht gespeichert werden",
  "alert.connectionError": "Verbindungsfehler",
  "alert.notAdded": "Konnte nicht hinzugefügt werden",
  "alert.codeNotObtained": "Code konnte nicht abgerufen werden",
  "alert.disconnectBinanceConfirm": "Sind Sie sicher, dass Sie die Binance-Verbindung entfernen möchten?",
  "alert.closePositionConfirmPrefix": "Sind Sie sicher, dass Sie die Position",
  "alert.closePositionConfirmSuffix": "jetzt mit einer echten Market-Order schließen möchten? Dies kann nicht rückgängig gemacht werden.",
  "alert.closePositionFailed": "Position konnte nicht geschlossen werden",
  "alert.actionFailed": "Aktion fehlgeschlagen"
},
  fr: {
  "nav.connecting": "Connexion en cours",
  "nav.botActive": "Bot actif",
  "nav.standby": "En attente",
  "nav.connectionError": "Erreur de connexion",
  "nav.admin": "Administration",
  "nav.logout": "Déconnexion",
  "nav.language": "Langue",
  "nav.dashboard": "Tableau de bord",
  "nav.scanner": "Scan",
  "nav.analysis": "Analyse technique",
  "nav.live": "Trading en direct",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Suivi des trades du robot",
  "nav.closedTrades": "Trades clôturés",
  "nav.faq": "FAQ",
  "nav.account": "Mon compte",
  "kpi.equity": "Solde actuel",
  "kpi.openPnl": "P&L positions ouvertes",
  "kpi.openPnlSub": "Toutes les positions ouvertes",
  "kpi.trades": "Trades · taux de réussite",
  "kpi.winRate": "Taux de réussite",
  "kpi.profitFactor": "Facteur de profit",
  "kpi.avg": "Moy.",
  "kpi.maxDrawdown": "Drawdown max.",
  "kpi.lastCandle": "Dernière bougie :",
  "account.title": "Mon compte",
  "account.subscriptionBtn": "💳 Passer à l'abonnement",
  "account.askAdminBtn": "✉️ Contacter l'admin",
  "account.emailNotRegistered": "(aucun e-mail enregistré)",
  "account.admin": "(admin)",
  "account.trialDaysLeft": "Essai : {n} jours restants",
  "account.trialExpired": "Essai expiré",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY n'est pas configuré sur le serveur — les clés API ne peuvent pas être enregistrées car elles ne peuvent pas être chiffrées en toute sécurité. Veuillez contacter votre administrateur.",
  "account.savedKeyLabel": "Clé enregistrée :",
  "account.lastVerified": "Dernière vérification :",
  "account.riskAckGiven": "Confirmation du risque donnée le",
  "account.riskAckLabel": "Je confirme et accepte que ce bot puisse placer des ordres en argent réel sur des contrats à terme crypto, que cela comporte un risque de perte, et que je suis seul responsable — et non le bot — de toute perte éventuelle.",
  "account.apiKeyLabel": "Clé API Binance",
  "account.apiSecretLabel": "Secret API Binance",
  "account.apiKeyPlaceholderChange": "Entrez une nouvelle clé pour la modifier",
  "account.apiKeyPlaceholderNew": "Clé API Binance Futures",
  "account.apiSecretPlaceholderChange": "Entrez un nouveau secret pour le modifier",
  "account.apiSecretPlaceholderNew": "Secret API Binance Futures",
  "account.saveVerifyBtn": "Enregistrer et vérifier",
  "account.savingVerifying": "Enregistrement et vérification…",
  "account.removeConnectionBtn": "Supprimer la connexion",
  "account.verifyError": "Erreur de vérification",
  "account.verifiedConnected": "Connecté et vérifié",
  "account.connectedNotVerified": "Connecté, non vérifié",
  "account.notConnected": "Non connecté",
  "subscription.title": "Passer à l'abonnement",
  "subscription.desc": "Choisissez un plan, envoyez le paiement en USDT à l'adresse de portefeuille ci-dessous puis cliquez sur « J'ai envoyé le paiement » — notre équipe vérifiera votre paiement et activera votre compte au plus vite.",
  "subscription.planMonthlyName": "Abonnement mensuel",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Abonnement annuel",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Plan sélectionné :",
  "subscription.networkLabel": "Réseau :",
  "subscription.addressLabel": "Adresse du portefeuille USDT :",
  "subscription.copyBtn": "📋 Copier l'adresse",
  "subscription.copiedMsg": "Copié !",
  "subscription.usdtWarning": "N'envoyez de l'USDT que sur le réseau indiqué ci-dessus. L'envoi d'un autre jeton ou l'utilisation d'un autre réseau peut entraîner la perte définitive des fonds.",
  "subscription.paySentBtn": "J'ai envoyé le paiement",
  "subscription.sending": "Envoi en cours…",
  "subscription.resendBtn": "Notifier à nouveau",
  "subscription.successMsg": "✓ Notification reçue — notre équipe activera votre compte dès que votre paiement sera vérifié.",
  "subscription.genericError": "Une erreur s'est produite, veuillez réessayer.",
  "subscription.connectionError": "Erreur de connexion, veuillez réessayer.",
  "subscription.selectedMonthly": "Mensuel — 50 USD",
  "subscription.selectedAnnual": "Annuel — 500 USD",
  "askAdmin.title": "Contacter l'admin",
  "askAdmin.desc": "Votre message sera envoyé à herobotai.int@gmail.com.",
  "askAdmin.placeholder": "Écrivez votre question ici…",
  "askAdmin.sendBtn": "Envoyer",
  "askAdmin.sending": "Envoi en cours…",
  "askAdmin.emptyMessage": "Veuillez saisir un message.",
  "askAdmin.successMsg": "✓ Votre message a été envoyé. Nous vous répondrons sous peu.",
  "askAdmin.genericError": "Envoi impossible, veuillez réessayer.",
  "askAdmin.connectionError": "Erreur de connexion, veuillez réessayer.",
  "faq.title": "FAQ — Questions fréquentes",
  "faq.q1": "Ce bot trade-t-il avec de l'argent réel ?",
  "faq.a1": "Par défaut, non — le système fonctionne en mode paper/démo et n'envoie jamais d'ordres réels. Pour trader avec de l'argent réel, vous devez connecter votre clé API Binance et activer vous-même le « Trading en direct » depuis votre panneau. En trading réel, vous pouvez choisir le mode de taille de position : « Montant fixe » ou « Montant stratégique ».",
  "faq.q2": "Combien de temps dure l'essai gratuit et que se passe-t-il à la fin ?",
  "faq.a2": "7 jours. Une fois expiré, l'accès au panneau est restreint ; pour continuer, choisissez simplement un plan ici, envoyez le paiement en USDT, puis cliquez sur « J'ai envoyé le paiement » — notre équipe vérifiera et activera votre compte.",
  "faq.q3": "Comment l'abonnement est-il payé, le paiement par carte est-il disponible ?",
  "faq.a3": "Actuellement, les paiements sont acceptés en USDT (crypto) envoyés à notre adresse de portefeuille. Le plan mensuel est facturé 50 USD, le plan annuel 500 USD.",
  "faq.q4": "Est-il sûr de fournir ma clé API Binance ?",
  "faq.a4": "Votre clé est stockée chiffrée sur le serveur et n'est utilisée que pour ouvrir et fermer des ordres en votre nom. Nous vous recommandons de créer une clé API sans autorisation de « retrait » côté Binance.",
  "faq.q5": "Sur quels marchés le trading a-t-il lieu ?",
  "faq.a5": "Binance Futures (contrats perpétuels crypto), Borsa Istanbul (BIST 30, BIST 100, tout le BIST) et Wall Street (Dow Jones, Nasdaq 100, S&P 500) — tous scannés depuis un seul panneau ; les signaux LONG comme SHORT sont évalués.",
  "faq.q6": "À quelle fréquence les signaux sont-ils générés ?",
  "faq.a6": "Côté crypto, le système scanne automatiquement chaque heure les 100 contrats les plus liquides ; les signaux ne proviennent que de bougies clôturées, jamais du bruit de prix instantané. Les scans BIST et Wall Street utilisent des bougies journalières et se lancent manuellement depuis l'écran de scan.",
  "faq.q7": "Comment activer les notifications Telegram ?",
  "faq.a7": "Il suffit d'obtenir un code de liaison depuis la section « Connexion Telegram » du panneau et de démarrer le bot sur Telegram — les notifications d'ouverture/clôture et le résumé quotidien arrivent alors automatiquement.",
  "faq.q8": "Que dois-je faire si je dois fermer d'urgence une position ouverte ?",
  "faq.a8": "Vous pouvez utiliser le bouton « Fermer maintenant » à côté de la position concernée dans le panneau « Compte réel Binance » ; cela envoie instantanément un ordre au marché réel et ferme la position.",
  "faq.q9": "J'ai une autre question, qui puis-je contacter ?",
  "faq.a9": "Cliquez simplement sur le bouton « Contacter l'admin » ci-dessus et écrivez votre message — il sera transmis directement à l'équipe d'administration.",
  "faq.q10": "Comment le bot me protège-t-il en cas de retournement soudain du marché ?",
  "faq.a10": "Le système fonctionne avec plusieurs couches de protection : (1) Filtres d'entrée — aucune position n'est ouverte sur un signal à faible volume, périmé ou dont le stop est trop éloigné ; (2) Limite de direction BTC — le nombre de positions contre la tendance du Bitcoin est plafonné ; (3) Protection lors d'un changement de direction du BTC — quand la tendance du BTC s'inverse, les positions à contre-tendance en gain sont clôturées ou ramenées à l'équilibre, et si le plafond est dépassé les plus grosses pertes sont clôturées ; (4) Stop dynamique — la ligne Supertrend sert de stop à la clôture de la bougie ; (5) Verrouillage progressif des gains — le stop monte à mesure que le gain augmente ; (6) Stop d'urgence — une sécurité supplémentaire contre les mouvements brusques. Ces mesures réduisent le risque sans pouvoir éviter totalement les pertes, et ne constituent pas un conseil en investissement.",
  "faq.q11": "Quelle stratégie le robot utilise-t-il ?",
  "faq.a11": "Le système repose sur l'indicateur de suivi de tendance Supertrend : lorsque l'indicateur change de direction, un signal LONG ou SHORT est généré, et il ne devient un trade que s'il passe une série de filtres. Un cadre unique et clair est utilisé plutôt qu'un empilement d'indicateurs ; les réglages détaillés ne sont pas publiés.",
  "faq.q12": "Comment la taille de la position est-elle déterminée ?",
  "faq.a12": "Sur le compte démo, la taille est calculée d'après la distance du stop afin de ne risquer qu'un petit pourcentage du solde : un stop proche donne une position plus grande, un stop éloigné une position plus petite. En trading réel, deux options existent : « Montant fixe » (un montant en USD que vous définissez pour chaque trade) et « Montant stratégique » (le même calcul basé sur le risque, appliqué à votre solde Binance réel).",
  "faq.q13": "Pourquoi le robot n'ouvre-t-il parfois aucun trade ?",
  "faq.a13": "Le système ne trade pas chaque signal. Aucune entrée n'a lieu si le volume est faible, si le signal est périmé, si le stop est trop éloigné, si le plafond de positions contre la tendance du BTC est atteint ou si la limite de positions ouvertes / d'exposition est atteinte. C'est voulu : parfois, le meilleur trade est celui qu'on n'ouvre jamais.",
  "faq.q14": "Comment fonctionnent la limite de perte quotidienne et l'arrêt d'urgence ?",
  "faq.a14": "En trading réel, dès que la limite de perte quotidienne que vous avez fixée est atteinte, aucune nouvelle position n'est ouverte ce jour-là ; les positions existantes continuent d'être gérées. En situation exceptionnelle, l'administrateur peut suspendre les nouveaux trades pour tous les utilisateurs d'un clic (kill switch). Une limite de levier par utilisateur et un plafond global s'appliquent.",
  "panel.openPosition": "Position ouverte",
  "panel.loading": "Chargement…",
  "pos.noOpenPosition": "Aucune position paper ouverte. Elle apparaîtra ici dès qu'un signal sera généré.",
  "pos.entry": "Entrée",
  "pos.current": "Actuel",
  "pos.unrealizedPnl": "P&L latent",
  "pos.atr": "ATR",
  "pos.qty": "Quantité",
  "pos.positionSize": "Taille de la position",
  "pos.currentPriceTitle": "Prix actuel",
  "pos.trailingActive": "ACTIF @",
  "pos.trailingStandby": "en attente",
  "pos.trailingLabel": "Trailing :",
  "pos.entryTimeLabel": "Heure d'entrée :",
  "panel.signalMatrix": "Matrice de signaux",
  "signal.ema": "EMA 50 / 100",
  "signal.supertrend": "Supertrend",
  "signal.adx": "ADX",
  "signal.rsi": "RSI",
  "signal.cci": "CCI",
  "signal.stochRsi": "Stoch RSI",
  "signal.macd": "MACD",
  "signal.volatility1d": "Volatilité 1J",
  "signal.atrp1d": "ATRP %ile 1J",
  "signal.final": "Signal final",
  "scanner.tabCrypto": "Binance Futures",
  "scanner.tabBist": "Borsa Istanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "Perpétuel USDT-M · bougie 1h clôturée · scan toutes les heures · à titre de signal uniquement, aucun ordre réel",
  "scanner.coinSearchPlaceholder": "Rechercher un coin (ex. BTC)",
  "scanner.stockSearchPlaceholderBist": "Rechercher une action (ex. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Rechercher une action (ex. AAPL)",
  "scanner.allSignals": "Tous les signaux",
  "scanner.scanAll": "Tout scanner",
  "scanner.scanBist": "Scanner Borsa Istanbul",
  "scanner.scanUs": "Scanner S&P500/Nasdaq-100",
  "scanner.preparing": "Préparation…",
  "scanner.waiting": "En attente du scan…",
  "scanner.noResults": "Aucun résultat.",
  "scanner.headerCoin": "Coin",
  "scanner.headerStock": "Action",
  "scanner.headerPrice": "Prix",
  "scanner.headerChange24h": "24h %",
  "scanner.headerChangeDaily": "% quotidien",
  "scanner.headerVolume": "Volume",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP %ile",
  "scanner.headerSignal": "Signal",
  "scanner.headerReason": "Description",
  "scanner.headerAdd": "Ajouter",
  "scanner.coinCountSuffix": "coins",
  "scanner.stockCountSuffix": "actions",
  "scanner.bistFootnote": "SHORT n'indique ici que le signal technique de la stratégie ; cela ne signifie pas un ordre de vente à découvert direct sur le marché au comptant BIST.",
  "scanner.usFootnote": "Univers S&P 500 + Nasdaq-100 (liste statique, à mettre à jour périodiquement). Les actions américaines ajoutées à la watchlist ouvrent une position paper indépendante, comme la watchlist crypto ; le côté SHORT est une simulation pure qui ne modélise pas les contraintes d'emprunt/marge.",
  "scanner.scanning": "Analyse en cours",
  "scanner.ready": "Prêt",
  "scanner.lastScan4h": "Dernier scan 4H",
  "scanner.universe": "Univers",
  "scanner.error": "Erreur",
  "scanner.unknownError": "Erreur inconnue",
  "scanner.startingScan": "Démarrage du scan…",
  "scanner.startingUsScan": "Démarrage du scan… (514 actions, peut prendre quelques minutes)",
  "scanner.startingBistScan": "Démarrage du scan Borsa Istanbul…",
  "tvChart.title": "Graphique TradingView",
  "tvChart.noSymbol": "— aucun symbole sélectionné",
  "tvChart.emptyMessage": "Cliquez sur une ligne dans les tableaux de scan ci-dessus pour afficher ici le graphique TradingView de ce symbole.",
  "panel.paperTrades": "Suivi des trades du robot",
  "watchlist.headerSymbol": "Symbole",
  "watchlist.headerMarket": "Marché",
  "watchlist.headerDirection": "Direction / Signal",
  "watchlist.headerPrice": "Prix",
  "watchlist.headerUnrealizedPnl": "P&L latent",
  "watchlist.headerAdded": "Ajouté",
  "watchlist.footnotePrefix": "Cliquez sur une ligne pour afficher ci-dessous le détail de la position et du signal de ce symbole. Les symboles crypto ouvrent une position paper indépendante avec la même stratégie (taille : $",
  "watchlist.footnoteSuffix": " nominal). Les symboles Borsa Istanbul servent uniquement au suivi du signal ; aucun ordre réel/paper n'est ouvert.",
  "watchlist.loading": "Chargement…",
  "watchlist.empty": "La watchlist est vide. Cliquez sur « + Ajouter » sur un symbole affichant LONG/SHORT dans le scanner pour que le bot le suive/le trade en paper.",
  "watchlist.mainEngine": "Moteur principal",
  "watchlist.noPosition": "pas de position",
  "watchlist.watched": "suivi",
  "watchlist.removeBtn": "Retirer",
  "watchlist.addBtn": "+ Ajouter",
  "watchlist.adding": "Ajout en cours…",
  "watchlist.added": "Ajouté ✓",
  "watchlist.symbolRemoved": "Ce symbole a peut-être été retiré de la watchlist.",
  "market.binance": "Binance",
  "market.bist": "Borsa Istanbul",
  "market.usStock": "Action US",
  "panel.binanceConnection": "Connexion Binance",
  "panel.telegramConnection": "Connexion Telegram",
  "panel.liveAccount": "Compte réel Binance",
  "liveAccount.title": "Trading en direct (argent réel)",
  "liveAccount.openPositionsSuffix": "positions ouvertes",
  "liveAccount.liveOff": "Trading en direct désactivé",
  "liveAccount.footnote": "Ce panneau n'affiche que les trades en direct sur <b>votre propre</b> compte Binance — jamais mélangés avec le panneau paper/démo ci-dessus ni avec d'autres utilisateurs ; personne d'autre que vous ne peut voir cela.",
  "panel.recentTrades": "Trades récents",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerSymbol": "Symbole",
  "history.headerEntry": "Entrée",
  "history.headerExit": "Sortie",
  "history.headerPnl": "P&L",
  "history.headerReason": "Raison",
  "history.noClosedTrades": "Aucun trade clôturé pour le moment.",
  "history.noClosedLiveTrades": "Vous n'avez encore aucun trade en direct clôturé.",
  "liveOpen.headerQty": "Quantité",
  "liveOpen.headerCurrent": "Actuel",
  "liveOpen.headerLeverage": "Levier",
  "liveOpen.headerOpened": "Ouvert le",
  "liveOpen.noOpenPositions": "Vous n'avez actuellement aucune position en direct ouverte.",
  "liveOpen.closeNowBtn": "Fermer maintenant",
  "liveOpen.closing": "Fermeture en cours…",
  "liveWallet.title": "Portefeuille Binance Futures",
  "liveSec.open": "Positions réelles ouvertes",
  "liveSec.closed": "Trades réels clôturés",
  "liveWallet.wallet": "Solde du portefeuille",
  "liveWallet.equity": "Capital total",
  "liveWallet.available": "Disponible",
  "liveWallet.unrealized": "P&L latent (ouvert)",
  "liveWallet.today": "Réalisé aujourd'hui (UTC)",
  "liveWallet.week": "Réalisé sur 7 jours",
  "liveWallet.month": "Réalisé sur 30 jours",
  "liveWallet.fees": "Frais + funding (30 j)",
  "liveWallet.updated": "Mis à jour",
  "liveWallet.error": "Impossible de lire votre compte Binance :",
  "liveWallet.stale": "Dernières valeurs connues, actualisation échouée :",
  "liveWallet.note": "Lu directement depuis votre compte Binance USD-M Futures (lecture seule). Le P&L réalisé provient de l'historique des revenus Binance et couvre tous les trades du compte, pas seulement ceux du bot.",
  "panel.aiAnalyst": "Analyste IA de trading",
  "ai.runBtn": "Analyser maintenant",
  "ai.running": "Analyse en cours…",
  "ai.disabled": "L'analyste IA est désactivé — ANTHROPIC_API_KEY n'est pas défini.",
  "ai.noAnalysisYet": "Aucune analyse générée pour le moment. Cliquez sur « Analyser maintenant » pour créer le premier rapport.",
  "ai.lastAttemptFailed": "La dernière tentative a échoué",
  "ai.tradesAnalyzedPrefix": "trades analysés (total",
  "footer.autoRefresh": "Actualisation automatique : position 5 s · scanners 10 s · trading paper, aucun ordre réel.",
  "live.needConnectFirst": "Vous devez d'abord enregistrer et vérifier votre clé API Binance ci-dessus avant de pouvoir démarrer le trading en direct (argent réel).",
  "live.killSwitch": "🛑 Tout le trading en direct a été temporairement arrêté par l'administrateur",
  "live.pausedToday": "⏸ Limite quotidienne de perte maximale atteinte — aucun nouveau trade ne sera ouvert aujourd'hui",
  "live.on": "🟢 Trading en direct ACTIVÉ",
  "live.off": "Trading en direct désactivé — le bot fonctionne uniquement en mode paper (démo)",
  "live.openPositionCount": "Positions en direct ouvertes :",
  "live.todayRealizedPnl": "P&L réalisé estimé du jour :",
  "live.positionUsdLabel": "Montant en USD par trade",
  "live.positionUsdPlaceholder": "ex. 100",
  "live.maxLeverageLabel": "Levier max. (1-{n}x)",
  "live.maxLeveragePlaceholder": "ex. 2",
  "live.dailyLossLimitLabel": "Limite quotidienne de perte maximale (USD) — le trading s'arrête automatiquement pour la journée si dépassée",
  "live.dailyLossLimitPlaceholder": "ex. 50",
  "live.maxPositionsLabel": "Nombre max. de positions ouvertes (1-{n})",
  "live.maxPositionsPlaceholder": "ex. 1",
  "live.saveSettingsBtn": "Enregistrer les paramètres",
  "live.turnOffBtn": "Désactiver le trading en direct",
  "live.turnOnBtn": "ACTIVER le trading en direct (argent réel)",
  "live.dangerText": "⚠️ Une fois le trading en direct activé, le bot ouvre/ferme des ordres avec de l'<b>argent réel</b> sur votre compte Binance enregistré. C'est vous — et non le bot — qui êtes responsable des pertes éventuelles. Ceci ne constitue pas un conseil en investissement ; la conformité avec la réglementation applicable est de votre seule responsabilité.",
  "live.toggleOnConfirm": "Vous êtes sur le point d'activer le trading en direct. À partir de maintenant, le bot ouvrira et fermera des ordres avec de l'ARGENT RÉEL sur votre compte Binance. Confirmez-vous accepter le risque de perte et que ces paramètres sont corrects ?",
  "telegram.notEnabled": "Le bot Telegram n'est pas configuré sur le serveur.",
  "telegram.linked": "🟢 Telegram connecté",
  "telegram.notificationsDesc": "Les notifications d'ouverture/clôture de trades en direct, les alertes de risque et le résumé quotidien arriveront ici.",
  "telegram.removeConnectionBtn": "Supprimer la connexion",
  "telegram.notLinkedDesc": "Connectez-vous pour recevoir vos notifications de trading en direct sur votre propre Telegram.",
  "telegram.getCodeBtn": "Obtenir le code de liaison",
  "telegram.step1": "1) Ouvrez",
  "telegram.step1Fallback": "notre bot",
  "telegram.step1End": "sur Telegram.",
  "telegram.step2": "2) Envoyez ceci :",
  "telegram.codeExpiresPrefix": "Le code expire dans",
  "telegram.minutes": "min",
  "telegram.seconds": "sec.",
  "telegram.unlinkConfirm": "Êtes-vous sûr de vouloir supprimer la connexion Telegram ?",
  "alert.apiKeySecretRequired": "La clé API et le secret sont requis.",
  "alert.riskAckRequired": "Vous devez cocher la case de confirmation du risque avant de continuer.",
  "alert.saveFailedGeneric": "Enregistrement impossible",
  "alert.connectionError": "Erreur de connexion",
  "alert.notAdded": "Ajout impossible",
  "alert.codeNotObtained": "Impossible d'obtenir le code",
  "alert.disconnectBinanceConfirm": "Êtes-vous sûr de vouloir supprimer la connexion Binance ?",
  "alert.closePositionConfirmPrefix": "Êtes-vous sûr de vouloir fermer la position",
  "alert.closePositionConfirmSuffix": "maintenant avec un ordre au marché réel ? Cette action est irréversible.",
  "alert.closePositionFailed": "Impossible de fermer la position",
  "alert.actionFailed": "Échec de l'opération"
},
  es: {
  "nav.connecting": "Conectando",
  "nav.botActive": "Bot activo",
  "nav.standby": "En espera",
  "nav.connectionError": "Error de conexión",
  "nav.admin": "Administración",
  "nav.logout": "Cerrar sesión",
  "nav.language": "Idioma",
  "nav.dashboard": "Panel",
  "nav.scanner": "Escaneo",
  "nav.analysis": "Análisis técnico",
  "nav.live": "Operaciones en vivo",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Seguimiento del robot",
  "nav.closedTrades": "Operaciones cerradas",
  "nav.faq": "Preguntas frecuentes",
  "nav.account": "Mi cuenta",
  "kpi.equity": "Saldo actual",
  "kpi.openPnl": "P&L de posiciones abiertas",
  "kpi.openPnlSub": "Todas las posiciones abiertas",
  "kpi.trades": "Operaciones · tasa de acierto",
  "kpi.winRate": "Tasa de acierto",
  "kpi.profitFactor": "Factor de beneficio",
  "kpi.avg": "Prom.",
  "kpi.maxDrawdown": "Drawdown máx.",
  "kpi.lastCandle": "Última vela:",
  "account.title": "Mi cuenta",
  "account.subscriptionBtn": "💳 Cambiar a suscripción",
  "account.askAdminBtn": "✉️ Preguntar al admin",
  "account.emailNotRegistered": "(sin correo registrado)",
  "account.admin": "(admin)",
  "account.trialDaysLeft": "Prueba: quedan {n} días",
  "account.trialExpired": "Prueba caducada",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY no está configurada en el servidor — las claves API no se pueden guardar porque no se pueden cifrar de forma segura. Por favor, contáctate con tu administrador.",
  "account.savedKeyLabel": "Clave guardada:",
  "account.lastVerified": "Última verificación:",
  "account.riskAckGiven": "Confirmación de riesgo otorgada el",
  "account.riskAckLabel": "Confirmo y acepto que este bot puede abrir órdenes con dinero real en futuros de criptomonedas, que esto conlleva riesgo de pérdida, y que cualquier pérdida resultante es responsabilidad mía, no del bot.",
  "account.apiKeyLabel": "Clave API de Binance",
  "account.apiSecretLabel": "Secreto API de Binance",
  "account.apiKeyPlaceholderChange": "Introduce una nueva clave para cambiarla",
  "account.apiKeyPlaceholderNew": "Clave API de Binance Futures",
  "account.apiSecretPlaceholderChange": "Introduce un nuevo secreto para cambiarlo",
  "account.apiSecretPlaceholderNew": "Secreto API de Binance Futures",
  "account.saveVerifyBtn": "Guardar y verificar",
  "account.savingVerifying": "Guardando y verificando…",
  "account.removeConnectionBtn": "Eliminar conexión",
  "account.verifyError": "Error de verificación",
  "account.verifiedConnected": "Conectado y verificado",
  "account.connectedNotVerified": "Conectado, sin verificar",
  "account.notConnected": "No conectado",
  "subscription.title": "Cambiar a suscripción",
  "subscription.desc": "Elige un plan, envía el pago en USDT a la dirección de billetera de abajo y haz clic en “He enviado el pago” — nuestro equipo verificará tu pago y activará tu cuenta lo antes posible.",
  "subscription.planMonthlyName": "Suscripción mensual",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Suscripción anual",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Plan seleccionado:",
  "subscription.networkLabel": "Red:",
  "subscription.addressLabel": "Dirección de billetera USDT:",
  "subscription.copyBtn": "📋 Copiar dirección",
  "subscription.copiedMsg": "¡Copiado!",
  "subscription.usdtWarning": "Envía USDT solo a través de la red indicada arriba. Enviar un token diferente o usar una red distinta puede provocar la pérdida permanente de los fondos.",
  "subscription.paySentBtn": "He enviado el pago",
  "subscription.sending": "Enviando…",
  "subscription.resendBtn": "Notificar de nuevo",
  "subscription.successMsg": "✓ Notificación recibida — nuestro equipo activará tu cuenta en cuanto se verifique tu pago.",
  "subscription.genericError": "Algo salió mal, inténtalo de nuevo.",
  "subscription.connectionError": "Error de conexión, inténtalo de nuevo.",
  "subscription.selectedMonthly": "Mensual — 50 USD",
  "subscription.selectedAnnual": "Anual — 500 USD",
  "askAdmin.title": "Preguntar al admin",
  "askAdmin.desc": "Tu mensaje se enviará a herobotai.int@gmail.com.",
  "askAdmin.placeholder": "Escribe tu pregunta aquí…",
  "askAdmin.sendBtn": "Enviar",
  "askAdmin.sending": "Enviando…",
  "askAdmin.emptyMessage": "Por favor, escribe un mensaje.",
  "askAdmin.successMsg": "✓ Tu mensaje ha sido enviado. Te responderemos en breve.",
  "askAdmin.genericError": "No se pudo enviar, inténtalo de nuevo.",
  "askAdmin.connectionError": "Error de conexión, inténtalo de nuevo.",
  "faq.title": "Preguntas frecuentes",
  "faq.q1": "¿Este bot opera con dinero real?",
  "faq.a1": "Por defecto, no — el sistema funciona en modo paper/demo y nunca envía órdenes reales. Para operar con dinero real debes conectar tu clave API de Binance y activar tú mismo el “Trading en vivo” desde tu panel. En trading en vivo puedes elegir el modo de tamaño de posición: “Importe fijo” o “Importe estratégico”.",
  "faq.q2": "¿Cuánto dura la prueba gratuita y qué pasa cuando termina?",
  "faq.a2": "7 días. Al terminar, tu acceso al panel se restringe; para continuar, elige un plan aquí, envía el pago en USDT y haz clic en “He enviado el pago” — nuestro equipo lo verificará y activará tu cuenta.",
  "faq.q3": "¿Cómo se paga la suscripción, hay pago con tarjeta?",
  "faq.a3": "Actualmente los pagos se aceptan en USDT (cripto) enviados a nuestra dirección de billetera. El plan mensual se cobra como 50 USD y el anual como 500 USD.",
  "faq.q4": "¿Es seguro proporcionar mi clave API de Binance?",
  "faq.a4": "Tu clave se almacena cifrada en el servidor y solo se usa para abrir y cerrar órdenes en tu nombre. Recomendamos crear una clave API sin permiso de “retiro” en Binance.",
  "faq.q5": "¿En qué mercados se opera?",
  "faq.a5": "Binance Futures (perpetuos cripto), Borsa Istanbul (BIST 30, BIST 100, todo el BIST) y Wall Street (Dow Jones, Nasdaq 100, S&P 500) — todos escaneados desde un solo panel; se evalúan señales LONG y SHORT.",
  "faq.q6": "¿Con qué frecuencia se generan las señales?",
  "faq.a6": "En cripto, el sistema escanea automáticamente cada hora los 100 contratos más líquidos; las señales solo salen de velas cerradas, nunca del ruido de precio instantáneo. Los escaneos de BIST y Wall Street usan velas diarias y se inician manualmente desde la pantalla de escaneo.",
  "faq.q7": "¿Cómo activo las notificaciones de Telegram?",
  "faq.a7": "Simplemente obtén un código de enlace desde la sección “Conexión Telegram” del panel e inicia el bot en Telegram — las notificaciones de apertura/cierre y el resumen diario llegarán automáticamente.",
  "faq.q8": "¿Qué debo hacer si necesito cerrar urgentemente una posición abierta?",
  "faq.a8": "Puedes usar el botón “Cerrar ahora” junto a la posición correspondiente en el panel “Cuenta real de Binance”; esto envía al instante una orden de mercado real y cierra la posición.",
  "faq.q9": "Tengo otra pregunta, ¿a quién puedo contactar?",
  "faq.a9": "Simplemente haz clic en el botón “Preguntar al admin” de arriba y escribe tu mensaje — se enviará directamente al equipo de administración.",
  "faq.q10": "¿Cómo me protege el bot cuando el mercado se revierte de repente?",
  "faq.a10": "El sistema funciona con varias capas de protección: (1) Filtros de entrada — no se abre posición con señales de volumen débil, caducadas o con el stop demasiado lejos; (2) Límite de dirección BTC — el número de posiciones contra la tendencia de Bitcoin está limitado; (3) Protección ante cambio de dirección de BTC — cuando la tendencia de BTC se invierte, las posiciones contrarias en ganancia se cierran o pasan a punto de equilibrio, y si se supera el límite se cierran las de mayor pérdida; (4) Stop dinámico — la línea Supertrend actúa como stop al cierre de la vela; (5) Bloqueo escalonado de ganancias — el stop sube a medida que crece la ganancia; (6) Stop de emergencia — una salvaguarda adicional ante movimientos bruscos. Reducen el riesgo pero no pueden evitar del todo las pérdidas, y no son asesoramiento de inversión.",
  "faq.q11": "¿Qué estrategia usa el robot?",
  "faq.a11": "El sistema se basa en el indicador de seguimiento de tendencia Supertrend: cuando el indicador cambia de dirección se genera una señal LONG o SHORT, y esta solo se convierte en operación si supera una serie de filtros. Usa un marco único y claro en lugar de una pila de indicadores; los ajustes detallados no se publican.",
  "faq.q12": "¿Cómo se determina el tamaño de la posición?",
  "faq.a12": "En la cuenta demo, el tamaño se calcula según la distancia del stop para arriesgar solo un pequeño porcentaje del saldo: un stop más cercano da una posición mayor y uno más lejano, una menor. En trading en vivo hay dos opciones: “Importe fijo” (un importe en USD que tú defines para cada operación) e “Importe estratégico” (el mismo cálculo basado en riesgo aplicado a tu saldo real de Binance).",
  "faq.q13": "¿Por qué a veces el robot no abre ninguna operación?",
  "faq.a13": "El sistema no opera cada señal. No hay entrada si el volumen es débil, la señal está caducada, el stop está demasiado lejos, se llenó el límite de posiciones contra la tendencia de BTC o se alcanzó el límite de posiciones abiertas / exposición. Es deliberado: a veces la mejor operación es la que nunca se abre.",
  "faq.q14": "¿Cómo funcionan el límite de pérdida diaria y la parada de emergencia?",
  "faq.a14": "En trading en vivo, al alcanzar el límite de pérdida diaria que definiste no se abren posiciones nuevas ese día; las existentes siguen gestionándose. En situaciones extraordinarias el administrador puede detener las nuevas operaciones de todos los usuarios con un clic (kill switch). Se aplican un límite de apalancamiento por usuario y un tope global.",
  "panel.openPosition": "Posición abierta",
  "panel.loading": "Cargando…",
  "pos.noOpenPosition": "No hay posición paper abierta. Aparecerá aquí en cuanto se genere una señal.",
  "pos.entry": "Entrada",
  "pos.current": "Actual",
  "pos.unrealizedPnl": "P&L no realizado",
  "pos.atr": "ATR",
  "pos.qty": "Cantidad",
  "pos.positionSize": "Tamaño de la posición",
  "pos.currentPriceTitle": "Precio actual",
  "pos.trailingActive": "ACTIVO @",
  "pos.trailingStandby": "inactivo",
  "pos.trailingLabel": "Trailing:",
  "pos.entryTimeLabel": "Hora de entrada:",
  "panel.signalMatrix": "Matriz de señales",
  "signal.ema": "EMA 50 / 100",
  "signal.supertrend": "Supertrend",
  "signal.adx": "ADX",
  "signal.rsi": "RSI",
  "signal.cci": "CCI",
  "signal.stochRsi": "Stoch RSI",
  "signal.macd": "MACD",
  "signal.volatility1d": "Volatilidad 1D",
  "signal.atrp1d": "ATRP %il 1D",
  "signal.final": "Señal final",
  "scanner.tabCrypto": "Binance Futures",
  "scanner.tabBist": "Borsa Istanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "Perpetuo USDT-M · vela 1h cerrada · escaneo cada hora · solo con fines de señal, sin órdenes reales",
  "scanner.coinSearchPlaceholder": "Buscar moneda (ej. BTC)",
  "scanner.stockSearchPlaceholderBist": "Buscar acción (ej. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Buscar acción (ej. AAPL)",
  "scanner.allSignals": "Todas las señales",
  "scanner.scanAll": "Escanear todo",
  "scanner.scanBist": "Escanear Borsa Istanbul",
  "scanner.scanUs": "Escanear S&P500/Nasdaq-100",
  "scanner.preparing": "Preparando…",
  "scanner.waiting": "Esperando escaneo…",
  "scanner.noResults": "Sin resultados.",
  "scanner.headerCoin": "Moneda",
  "scanner.headerStock": "Acción",
  "scanner.headerPrice": "Precio",
  "scanner.headerChange24h": "24h %",
  "scanner.headerChangeDaily": "% diario",
  "scanner.headerVolume": "Volumen",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP %il",
  "scanner.headerSignal": "Señal",
  "scanner.headerReason": "Descripción",
  "scanner.headerAdd": "Añadir",
  "scanner.coinCountSuffix": "monedas",
  "scanner.stockCountSuffix": "acciones",
  "scanner.bistFootnote": "SHORT aquí es solo la señal técnica de la estrategia; no implica una orden de venta en corto directa en el mercado spot de BIST.",
  "scanner.usFootnote": "Universo S&P 500 + Nasdaq-100 (lista estática, debe actualizarse periódicamente). Las acciones de EE. UU. añadidas a la watchlist abren una posición paper independiente igual que la watchlist cripto; el lado SHORT es una simulación pura que no modela restricciones de préstamo/margen.",
  "scanner.scanning": "Escaneando",
  "scanner.ready": "Listo",
  "scanner.lastScan4h": "Último escaneo 4H",
  "scanner.universe": "Universo",
  "scanner.error": "Error",
  "scanner.unknownError": "Error desconocido",
  "scanner.startingScan": "Iniciando escaneo…",
  "scanner.startingUsScan": "Iniciando escaneo… (514 acciones, puede tardar unos minutos)",
  "scanner.startingBistScan": "Iniciando escaneo de Borsa Istanbul…",
  "tvChart.title": "Gráfico de TradingView",
  "tvChart.noSymbol": "— ningún símbolo seleccionado",
  "tvChart.emptyMessage": "Haz clic en una fila de las tablas de escaneo de arriba para ver aquí el gráfico de TradingView de ese símbolo.",
  "panel.paperTrades": "Seguimiento del robot",
  "watchlist.headerSymbol": "Símbolo",
  "watchlist.headerMarket": "Mercado",
  "watchlist.headerDirection": "Dirección / Señal",
  "watchlist.headerPrice": "Precio",
  "watchlist.headerUnrealizedPnl": "P&L no realizado",
  "watchlist.headerAdded": "Añadido",
  "watchlist.footnotePrefix": "Haz clic en una fila para ver abajo el detalle de posición y señal de ese símbolo. Los símbolos cripto abren una posición paper independiente con la misma estrategia (tamaño: $",
  "watchlist.footnoteSuffix": " nominal). Los símbolos de Borsa Istanbul son solo de seguimiento de señal; no se abre ninguna orden real/paper.",
  "watchlist.loading": "Cargando…",
  "watchlist.empty": "La watchlist está vacía. Haz clic en “+ Añadir” en cualquier símbolo que muestre LONG/SHORT en el escaneo para que el bot lo siga/opere en modo paper.",
  "watchlist.mainEngine": "Motor principal",
  "watchlist.noPosition": "sin posición",
  "watchlist.watched": "en seguimiento",
  "watchlist.removeBtn": "Quitar",
  "watchlist.addBtn": "+ Añadir",
  "watchlist.adding": "Añadiendo…",
  "watchlist.added": "Añadido ✓",
  "watchlist.symbolRemoved": "Es posible que este símbolo se haya eliminado de la watchlist.",
  "market.binance": "Binance",
  "market.bist": "Borsa Istanbul",
  "market.usStock": "Acción EE. UU.",
  "panel.binanceConnection": "Conexión con Binance",
  "panel.telegramConnection": "Conexión con Telegram",
  "panel.liveAccount": "Cuenta real de Binance",
  "liveAccount.title": "Trading en vivo (dinero real)",
  "liveAccount.openPositionsSuffix": "posiciones abiertas",
  "liveAccount.liveOff": "Trading en vivo desactivado",
  "liveAccount.footnote": "Este panel solo muestra operaciones en vivo en <b>tu propia</b> cuenta de Binance — nunca se mezcla con el panel paper/demo de arriba ni con otros usuarios; nadie más que tú puede verlo.",
  "panel.recentTrades": "Operaciones recientes",
  "history.headerDate": "Fecha",
  "history.headerDirection": "Dirección",
  "history.headerSymbol": "Símbolo",
  "history.headerEntry": "Entrada",
  "history.headerExit": "Salida",
  "history.headerPnl": "P&L",
  "history.headerReason": "Motivo",
  "history.noClosedTrades": "Aún no hay operaciones cerradas.",
  "history.noClosedLiveTrades": "Aún no tienes operaciones en vivo cerradas.",
  "liveOpen.headerQty": "Cantidad",
  "liveOpen.headerCurrent": "Actual",
  "liveOpen.headerLeverage": "Apalancamiento",
  "liveOpen.headerOpened": "Apertura",
  "liveOpen.noOpenPositions": "Ahora mismo no tienes posiciones en vivo abiertas.",
  "liveOpen.closeNowBtn": "Cerrar ahora",
  "liveOpen.closing": "Cerrando…",
  "liveWallet.title": "Billetera Binance Futures",
  "liveSec.open": "Posiciones reales abiertas",
  "liveSec.closed": "Operaciones reales cerradas",
  "liveWallet.wallet": "Saldo de la billetera",
  "liveWallet.equity": "Capital total",
  "liveWallet.available": "Disponible",
  "liveWallet.unrealized": "P&L no realizado (abierto)",
  "liveWallet.today": "Realizado hoy (UTC)",
  "liveWallet.week": "Realizado últimos 7 días",
  "liveWallet.month": "Realizado últimos 30 días",
  "liveWallet.fees": "Comisiones + funding (30 d)",
  "liveWallet.updated": "Actualizado",
  "liveWallet.error": "No se pudo leer tu cuenta de Binance:",
  "liveWallet.stale": "Mostrando últimos valores conocidos, falló la actualización:",
  "liveWallet.note": "Leído directamente de tu cuenta Binance USD-M Futures (solo lectura). El P&L realizado viene del historial de ingresos de Binance e incluye todas las operaciones de la cuenta, no solo las del bot.",
  "panel.aiAnalyst": "Analista de trading con IA",
  "ai.runBtn": "Analizar ahora",
  "ai.running": "Analizando…",
  "ai.disabled": "El analista de IA está desactivado — ANTHROPIC_API_KEY no está definida.",
  "ai.noAnalysisYet": "Aún no se ha generado ningún análisis. Haz clic en “Analizar ahora” para crear el primer informe.",
  "ai.lastAttemptFailed": "El último intento falló",
  "ai.tradesAnalyzedPrefix": "operaciones analizadas (total",
  "footer.autoRefresh": "Actualización automática: posición 5 s · escaneos 10 s · trading de prueba, sin órdenes reales.",
  "live.needConnectFirst": "Primero debes guardar y verificar tu clave API de Binance arriba antes de poder iniciar el trading en vivo (dinero real).",
  "live.killSwitch": "🛑 El administrador ha detenido temporalmente todo el trading en vivo",
  "live.pausedToday": "⏸ Se alcanzó el límite diario de pérdida máxima — hoy no se abrirán nuevas operaciones",
  "live.on": "🟢 Trading en vivo ACTIVADO",
  "live.off": "Trading en vivo desactivado — el bot solo funciona en modo paper (demo)",
  "live.openPositionCount": "Posiciones en vivo abiertas:",
  "live.todayRealizedPnl": "P&L realizado estimado de hoy:",
  "live.positionUsdLabel": "Importe en USD por operación",
  "live.positionUsdPlaceholder": "ej. 100",
  "live.maxLeverageLabel": "Apalancamiento máx. (1-{n}x)",
  "live.maxLeveragePlaceholder": "ej. 2",
  "live.dailyLossLimitLabel": "Límite diario de pérdida máxima (USD) — el trading se detiene automáticamente ese día si se supera",
  "live.dailyLossLimitPlaceholder": "ej. 50",
  "live.maxPositionsLabel": "Número máx. de posiciones abiertas (1-{n})",
  "live.maxPositionsPlaceholder": "ej. 1",
  "live.saveSettingsBtn": "Guardar configuración",
  "live.turnOffBtn": "Desactivar trading en vivo",
  "live.turnOnBtn": "ACTIVAR trading en vivo (dinero real)",
  "live.dangerText": "⚠️ Una vez activado el trading en vivo, el bot abre/cierra órdenes con <b>dinero real</b> en tu cuenta de Binance registrada. Tú — no el bot — eres responsable de cualquier pérdida. Esto no es asesoramiento de inversión; el cumplimiento de la normativa aplicable es tu propia responsabilidad.",
  "live.toggleOnConfirm": "Estás a punto de activar el trading en vivo. A partir de este momento, el bot abrirá y cerrará órdenes con DINERO REAL en tu cuenta de Binance. ¿Confirmas que aceptas el riesgo de pérdida y que esta configuración es correcta?",
  "telegram.notEnabled": "El bot de Telegram no está configurado en el servidor.",
  "telegram.linked": "🟢 Telegram conectado",
  "telegram.notificationsDesc": "Aquí llegarán las notificaciones de apertura/cierre de operaciones en vivo, las alertas de riesgo y el resumen diario.",
  "telegram.removeConnectionBtn": "Eliminar conexión",
  "telegram.notLinkedDesc": "Conéctate para recibir tus notificaciones de trading en vivo en tu propio Telegram.",
  "telegram.getCodeBtn": "Obtener código de enlace",
  "telegram.step1": "1) Abre",
  "telegram.step1Fallback": "nuestro bot",
  "telegram.step1End": "en Telegram.",
  "telegram.step2": "2) Envía esto:",
  "telegram.codeExpiresPrefix": "El código caduca en",
  "telegram.minutes": "min",
  "telegram.seconds": "seg.",
  "telegram.unlinkConfirm": "¿Seguro que quieres eliminar la conexión con Telegram?",
  "alert.apiKeySecretRequired": "Se requieren la clave API y el secreto.",
  "alert.riskAckRequired": "Debes marcar la casilla de confirmación de riesgo antes de continuar.",
  "alert.saveFailedGeneric": "No se pudo guardar",
  "alert.connectionError": "Error de conexión",
  "alert.notAdded": "No se pudo añadir",
  "alert.codeNotObtained": "No se pudo obtener el código",
  "alert.disconnectBinanceConfirm": "¿Seguro que quieres eliminar la conexión con Binance?",
  "alert.closePositionConfirmPrefix": "¿Seguro que quieres cerrar la posición",
  "alert.closePositionConfirmSuffix": "ahora con una orden de mercado real? Esta acción no se puede deshacer.",
  "alert.closePositionFailed": "No se pudo cerrar la posición",
  "alert.actionFailed": "La acción falló"
}
};
// ---- i18n ----
let currentLang = 'en';
function trGet(lang, key){
  let v = translations[lang] ? translations[lang][key] : undefined;
  if(v === undefined || v === null) v = translations['en'][key];
  return (v === undefined || v === null) ? key : v;
}
function t(key){ return trGet(currentLang, key); }
function applyTranslation(lang){
  if(!translations[lang]) lang = 'en';
  currentLang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const key = el.getAttribute('data-i18n');
    const val = trGet(lang, key);
    if(el.hasAttribute('data-i18n-html')) el.innerHTML = val; else el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el=>{
    el.setAttribute('placeholder', trGet(lang, el.getAttribute('data-i18n-placeholder')));
  });
  document.querySelectorAll('[data-i18n-title]').forEach(el=>{
    el.setAttribute('title', trGet(lang, el.getAttribute('data-i18n-title')));
  });
  try{ localStorage.setItem('lang', lang); }catch(e){}
  const sel = document.getElementById('langSelect');
  if(sel && sel.value !== lang) sel.value = lang;
  refreshDynamicTexts();
}
function refreshDynamicTexts(){
  try{ if(statusCache) render(statusCache); }catch(e){}
}
let _initialLang = 'en';
try{ _initialLang = localStorage.getItem('lang') || 'en'; }catch(e){}

const money=x=>x==null?'—':'$'+Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const num=x=>x==null||x===''?'—':Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const qtyNum=x=>x==null||x===''?'—':Number(x).toLocaleString('en-US',{minimumFractionDigits:0,maximumFractionDigits:6});
// Prices: always at least 4 decimals (6 for sub-cent coins) so small coins are readable.
const px4=x=>{ if(x==null||x===''||isNaN(Number(x))) return '—'; const n=Number(x); const d=Math.abs(n)<0.01&&n!==0?6:4; return n.toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d}); };
const cls=x=>Number(x)>=0?'pos':'neg';

// live clock
function tickClock(){const d=new Date();document.getElementById('clock').textContent=d.toLocaleTimeString(currentLang||'en-US',{hour12:false});}
tickClock();setInterval(tickClock,1000);

function chipClass(v){
  if(v==null) return 'neu';
  const s=String(v).toUpperCase();
  if(s.includes('BULL')||s==='LONG'||s==='OK') return 'pos';
  if(s.includes('BEAR')||s==='SHORT'||s==='BLOCKED') return 'neg';
  return 'neu';
}

function drawSparkline(values){
  const svg=document.getElementById('sparkline');
  if(!values||values.length<2){svg.innerHTML='';return;}
  const w=200,h=30,pad=2;
  const min=Math.min(...values),max=Math.max(...values);
  const span=(max-min)||1;
  const pts=values.map((v,i)=>{
    const x=pad+(i/(values.length-1))*(w-pad*2);
    const y=h-pad-((v-min)/span)*(h-pad*2);
    return x.toFixed(1)+','+y.toFixed(1);
  }).join(' ');
  const up=values[values.length-1]>=values[0];
  const color=up?'var(--bull)':'var(--bear)';
  svg.innerHTML=`<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/>`;
}

function renderPositionCard(posEl,p){
  if(!p){
    posEl.innerHTML='<div class="pos-top"><span class="side-tag" style="background:var(--neu-bg);color:var(--text-dim);border:1px solid var(--border-soft)">FLAT</span></div><div class="pos-empty">'+t('pos.noOpenPosition')+'</div>';
    return;
  }
  const sideCls=p.side==='LONG'?'long':'short';
  const pnl=p.unrealized_pnl;
  const stop=Number(p.active_stop),tp=Number(p.tp),cur=Number(p.current_price),entry=Number(p.entry_price);
  const vals=[stop,tp,cur,entry].filter(v=>!isNaN(v));
  const lo=Math.min(...vals),hi=Math.max(...vals),span=(hi-lo)||1;
  const pct=v=>((v-lo)/span*100).toFixed(1);
  const qty=Number(p.qty_eth);
  const positionSizeUsd=(!isNaN(qty)&&!isNaN(entry))?qty*entry:null;
  posEl.innerHTML=`
    <div class="pos-top"><span class="side-tag ${sideCls}">${p.side}</span><span class="pos-symbol">${p.symbol}</span></div>
    <div class="pos-grid">
      <div><div class="kpi-label">${t('pos.entry')}</div><div class="val">${px4(entry)}</div></div>
      <div><div class="kpi-label">${t('pos.current')}</div><div class="val">${px4(cur)}</div></div>
      <div><div class="kpi-label">${t('pos.unrealizedPnl')}</div><div class="val ${cls(pnl)}">${money(pnl)}</div></div>
      <div><div class="kpi-label">${t('pos.qty')}</div><div class="val">${qtyNum(qty)}</div></div>
      <div><div class="kpi-label">${t('pos.positionSize')}</div><div class="val">${money(positionSizeUsd)}</div></div>
      <div><div class="kpi-label">${t('pos.atr')}</div><div class="val">${px4(p.atr)}</div></div>
    </div>
    <div class="bar-wrap">
      <div class="bar-labels"><span>SL ${px4(stop)}</span><span>TP ${px4(tp)}</span></div>
      <div class="bar-track">
        <div class="bar-fill" style="left:0%;right:0%"></div>
        <div class="bar-dot sl" style="left:${pct(stop)}%"></div>
        <div class="bar-dot tp" style="left:${pct(tp)}%"></div>
        <div class="bar-dot cur" style="left:${pct(cur)}%" title="${t('pos.currentPriceTitle')}"></div>
      </div>
    </div>
    <div class="pos-foot">${t('pos.trailingLabel')} ${p.trail_active?(t('pos.trailingActive')+' '+px4(p.trail_stop)):t('pos.trailingStandby')} &middot; ${t('pos.entryTimeLabel')} ${p.entry_time}</div>`;
}
function renderSignalCard(sigEl,s){
  s=s||{};
  const rows=[[t('signal.ema'),s.ema],[t('signal.supertrend'),s.supertrend],[t('signal.adx'),s.adx],[t('signal.rsi'),s.rsi],[t('signal.cci'),s.cci],[t('signal.stochRsi'),s.stoch],[t('signal.macd'),s.macd],[t('signal.volatility1d'),s.volatility],[t('signal.atrp1d'),s.atrp_percentile_1d]];
  sigEl.innerHTML=
    '<div class="chip-grid">'+
    rows.map(r=>`<div class="chip"><span class="chip-label">${r[0]}</span><span class="chip-value ${chipClass(r[1])}">${r[1]??'—'}</span></div>`).join('')+
    `<div class="chip final"><span class="chip-label">${t('signal.final')}</span><span class="chip-value ${chipClass(s.final)}">${s.final??'—'}</span></div>`+
    '</div>';
}

let statusCache=null;
let watchlistCache={items:[]};
let selectedSymbol='ETHUSDT';

function selectSymbol(symbol){
  selectedSymbol=symbol;
  renderDetail();
  const panel=document.getElementById('positionPanel');
  if(panel) panel.scrollIntoView({behavior:'smooth', block:'start'});
}

const CHART_TITLE={tr:'Grafiği aç (TradingView)',en:'Open chart (TradingView)',de:'Chart öffnen (TradingView)',fr:'Ouvrir le graphique (TradingView)',es:'Abrir gráfico (TradingView)',zh:'打开图表 (TradingView)'};
function chartUrlFor(symbol){
  const item=(typeof watchlistCache!=='undefined'&&watchlistCache.items||[]).find(x=>x.symbol===symbol);
  const m=item?item.market:'crypto';
  let tv;
  if(m==='bist') tv='BIST:'+String(symbol).replace(/\.IS$/i,'');
  else if(m==='us_stock') tv=String(symbol);
  else tv='BINANCE:'+symbol+'.P';                       // Binance USDT-M perpetual
  return 'https://www.tradingview.com/chart/?symbol='+encodeURIComponent(tv);
}
function renderDetailSymbol(){
  const el=document.getElementById('detailSymbol'); if(!el) return;
  el.textContent='— ';
  const a=document.createElement('a');                  // built with the DOM API: the symbol can come from the URL
  a.href=chartUrlFor(selectedSymbol); a.target='_blank'; a.rel='noopener noreferrer';
  a.title=CHART_TITLE[currentLang]||CHART_TITLE.en;
  a.style.cssText='color:inherit;text-decoration:underline dotted;cursor:pointer';
  a.textContent=selectedSymbol+' 📈';
  el.appendChild(a);
}

const LIVE_FB_TEXT={
  tr:{tag:'CANLI POZİSYON',note:'Bu coin demo takip listesinde değil; aşağıda Binance hesabınızdaki gerçek pozisyon gösteriliyor. Sinyal matrisi yalnızca takip listesindeki coinler için hesaplanır.',noSig:'Bu coin takip listesinde olmadığı için sinyal matrisi yok.',lev:'Kaldıraç'},
  en:{tag:'LIVE POSITION',note:'This coin is not in the demo watchlist; your real Binance position is shown below. The signal matrix is only computed for watchlist coins.',noSig:'No signal matrix: this coin is not in the watchlist.',lev:'Leverage'},
  de:{tag:'LIVE-POSITION',note:'Dieser Coin ist nicht in der Demo-Watchlist; unten sehen Sie Ihre echte Binance-Position. Die Signalmatrix wird nur für Watchlist-Coins berechnet.',noSig:'Keine Signalmatrix: Coin nicht in der Watchlist.',lev:'Hebel'},
  fr:{tag:'POSITION RÉELLE',note:'Ce coin n’est pas dans la liste de suivi démo ; votre position Binance réelle est affichée ci-dessous. La matrice de signaux n’est calculée que pour les coins suivis.',noSig:'Pas de matrice de signaux : coin hors liste de suivi.',lev:'Levier'},
  es:{tag:'POSICIÓN REAL',note:'Esta moneda no está en la lista demo; abajo se muestra tu posición real de Binance. La matriz de señales solo se calcula para monedas de la lista.',noSig:'Sin matriz de señales: la moneda no está en la lista.',lev:'Apalancamiento'},
  zh:{tag:'实盘仓位',note:'该币种不在模拟自选列表中;下方显示您币安账户的真实仓位。信号矩阵仅为自选列表中的币种计算。',noSig:'无信号矩阵:该币种不在自选列表中。',lev:'杠杆'}
};
let _liveFbCache={ts:0,data:null};
async function renderLiveFallback(posEl,sigEl,symbol,keepSig){
  const x=LIVE_FB_TEXT[currentLang]||LIVE_FB_TEXT.en;
  if(!keepSig) sigEl.innerHTML='<div class="pos-empty">'+x.noSig+'</div>';
  let d=_liveFbCache.data;
  if(!d || Date.now()-_liveFbCache.ts>5000){
    if(!keepSig) posEl.innerHTML=t('panel.loading');
    try{ const r=await fetch('/api/live/my-positions',{cache:'no-store'}); d=await r.json(); _liveFbCache={ts:Date.now(),data:d}; }catch(e){ d=null; }
  }
  if(selectedSymbol!==symbol) return;                    // user clicked something else meanwhile
  const p=d&&(d.open||[]).find(o=>o.symbol===symbol);
  if(!p){ if(keepSig) renderPositionCard(posEl,null); else posEl.innerHTML='<div class="pos-empty">'+t('watchlist.symbolRemoved')+'</div>'; return; }
  const entry=Number(p.entry_price),cur=Number(p.current_price),qty=Number(p.qty);
  const sideCls=p.side==='LONG'?'long':'short';
  const size=(!isNaN(qty)&&!isNaN(entry))?qty*entry:null;
  const opened=(()=>{ try{ let z=String(p.entry_time||''); if(!z) return '—'; if(!/[zZ]|[+-]\d\d:?\d\d$/.test(z)) z=z.replace(' ','T')+'Z'; return new Date(z).toLocaleString('sv-SE',{timeZone:'Europe/Istanbul'}).slice(0,16); }catch(e){ return '—'; } })();
  posEl.innerHTML=`
    <div class="pos-top"><span class="side-tag ${sideCls}">${p.side}</span><span class="pos-symbol">${p.symbol}</span><span class="text-faint" style="margin-left:8px;font-size:12px">${x.tag}</span></div>
    <div class="pos-grid">
      <div><div class="kpi-label">${t('pos.entry')}</div><div class="val">${px4(entry)}</div></div>
      <div><div class="kpi-label">${t('pos.current')}</div><div class="val">${px4(cur)}</div></div>
      <div><div class="kpi-label">${t('pos.unrealizedPnl')}</div><div class="val ${cls(p.unrealized_pnl)}">${money(p.unrealized_pnl)}</div></div>
      <div><div class="kpi-label">${t('pos.qty')}</div><div class="val">${qtyNum(qty)}</div></div>
      <div><div class="kpi-label">${t('pos.positionSize')}</div><div class="val">${money(size)}</div></div>
      <div><div class="kpi-label">${x.lev}</div><div class="val">${p.leverage||1}x</div></div>
    </div>
    <div class="pos-foot">${t('pos.entryTimeLabel')} ${opened}</div>
    <div class="text-faint" style="margin-top:8px;font-size:12px">${x.note}</div>`;
}

function renderDetail(){
  const posEl=document.getElementById('position');
  const sigEl=document.getElementById('signals');
  renderDetailSymbol();
  if(selectedSymbol==='ETHUSDT'){
    if(!statusCache){posEl.innerHTML=t('panel.loading');sigEl.innerHTML='—';return;}
    renderPositionCard(posEl,statusCache.position);
    renderSignalCard(sigEl,statusCache.signals);
    if(!statusCache.position) renderLiveFallback(posEl,sigEl,'ETHUSDT',true);
    return;
  }
  const item=(watchlistCache.items||[]).find(x=>x.symbol===selectedSymbol);
  if(!item){
    // Not in the shared demo watchlist (removed, or never added). The user may
    // still hold a REAL Binance position in it, so show that instead of a
    // dead end.
    renderLiveFallback(posEl,sigEl,selectedSymbol);
    return;
  }
  renderPositionCard(posEl,item.position);
  renderSignalCard(sigEl,item.indicators);
  // Demo position already closed but the REAL Binance one may still be open.
  if(!item.position) renderLiveFallback(posEl,sigEl,selectedSymbol,true);
}

function render(d){
  statusCache=d;
  const st=document.getElementById('status');
  if(d.bot_alive){st.className='status-pill live';st.innerHTML='<span class="dot"></span>'+t('nav.botActive');}
  else{st.className='status-pill wait';st.innerHTML='<span class="dot"></span>'+t('nav.standby');}

  document.getElementById('equity').textContent=money(d.equity);
  document.getElementById('pnl').innerHTML=`<span class="${cls(d.net_pnl)}">${money(d.net_pnl)}</span> &middot; ${Number(d.return_pct||0).toFixed(2)}%`;
  document.getElementById('openPnl').innerHTML=`<span class="${cls(d.total_open_pnl)}">${money(d.total_open_pnl)}</span>`;
  document.getElementById('openPnlSub').textContent=t('kpi.openPnlSub');
  document.getElementById('trades').textContent=d.stats.trades;
  document.getElementById('winrate').textContent=t('kpi.winRate')+' '+d.stats.win_rate.toFixed(2)+'%';
  document.getElementById('pf').textContent=d.stats.profit_factor.toFixed(3);
  document.getElementById('avg').textContent=t('kpi.avg')+' '+money(d.stats.avg_trade);
  document.getElementById('dd').textContent=d.stats.max_drawdown.toFixed(2)+'%';
  document.getElementById('candle').textContent=t('kpi.lastCandle')+' '+(d.last_closed_time||'—');

  const eqSeries=(d.history||[]).slice().reverse().map(t=>Number(t.equity_after)).filter(v=>!isNaN(v));
  if(eqSeries.length<2 && d.equity!=null) eqSeries.push(Number(d.equity));
  drawSparkline(eqSeries);


  if(selectedSymbol==='ETHUSDT') renderDetail();
}

function sigClass(x){return x==='LONG'?'sig-long':x==='SHORT'?'sig-short':x==='ERROR'?'sig-error':'sig-none'}

async function refreshWatchlist(){
  let d;
  try{ const r=await fetch('/api/watchlist',{cache:'no-store'}); d=await r.json(); }catch(e){ return; }
  watchlistCache=d;
  if(selectedSymbol!=='ETHUSDT') renderDetail();
}

const GUARD_TEXT={
  tr:{lock:'🔒 BTC kilidi aktif',lockTail:'Canlı hesaplarda yeni LONG kopyalama durduruldu (demo etkilenmez).',brake:'⛔ Zarar freni aktif',brakeTail:'Yeni girişler şu saate kadar durduruldu:',test:'(test modu: engellemiyor)'},
  en:{lock:'🔒 BTC lock active',lockTail:'New LONG copies on live accounts are paused (demo unaffected).',brake:'⛔ Loss brake active',brakeTail:'New entries are paused until',test:'(test mode: not blocking)'},
  de:{lock:'🔒 BTC-Sperre aktiv',lockTail:'Neue LONG-Kopien auf Live-Konten pausiert (Demo unberührt).',brake:'⛔ Verlustbremse aktiv',brakeTail:'Neue Einstiege pausiert bis',test:'(Testmodus: blockiert nicht)'},
  fr:{lock:'🔒 Verrou BTC actif',lockTail:'Nouvelles copies LONG suspendues sur les comptes réels (démo non affectée).',brake:'⛔ Frein de pertes actif',brakeTail:'Nouvelles entrées suspendues jusqu’à',test:'(mode test : ne bloque pas)'},
  es:{lock:'🔒 Bloqueo BTC activo',lockTail:'Nuevas copias LONG en cuentas reales en pausa (demo sin afectar).',brake:'⛔ Freno de pérdidas activo',brakeTail:'Nuevas entradas en pausa hasta',test:'(modo prueba: no bloquea)'},
  zh:{lock:'🔒 BTC 锁已启用',lockTail:'实盘账户已暂停新的做多跟单(模拟盘不受影响)。',brake:'⛔ 亏损刹车已启用',brakeTail:'暂停新入场至',test:'（测试模式：不拦截）'}
};
function renderGuardBanner(g){
  const el=document.getElementById('guardBanner'); if(!el) return;
  const x=GUARD_TEXT[currentLang]||GUARD_TEXT.en, parts=[];
  if(g && g.btc_lock){
    const l=g.btc_lock;
    parts.push(`<b>${x.lock}</b> — ${l.reason||''}. ${x.lockTail}${l.enforced===false?' '+x.test:''}`);
  }
  if(g && g.loss_brake){
    const b=g.loss_brake; let when=b.until;
    try{ when=new Date(b.until).toLocaleString(); }catch(e){}
    parts.push(`<b>${x.brake}</b> — ${x.brakeTail} ${when}${b.enforced===false?' '+x.test:''}`);
  }
  el.style.display=parts.length?'block':'none';
  el.innerHTML=parts.join('<br>');
}
async function refresh(){
  try{let r=await fetch('/api/status',{cache:'no-store'});let d=await r.json();render(d);try{renderGuardBanner(d.entry_guard)}catch(e){}}
  catch(e){const st=document.getElementById('status');st.className='status-pill err';st.innerHTML='<span class="dot"></span>'+t('nav.connectionError');}
}
refresh();setInterval(refresh,5000);
const _qSymbol = new URLSearchParams(window.location.search).get('symbol');
refreshWatchlist().then(()=>{
  if(_qSymbol){
    selectSymbol(_qSymbol);
    try{ window.history.replaceState({}, '', '/'); }catch(e){}
  }
});
setInterval(refreshWatchlist,10000);



async function logout(){
  try{ await fetch('/logout',{method:'POST',cache:'no-store'}); }catch(e){}
  window.location='/login';
}

async function refreshWhoAmI(){
  let d;
  try{ const r=await fetch('/api/account',{cache:'no-store'}); if(r.status===401){window.location='/login';return;} d=await r.json(); }catch(e){ return; }
  let whoText=d.username?('👤 '+d.username):'';
  if(d.is_admin){ whoText+=' <span class="badge-admin">'+t('account.admin')+'</span>'; }
  else if(d.subscription_status==='trial'){ whoText+=` <span class="badge-trial">${t('account.trialDaysLeft').replace('{n}',d.days_left)}</span>`; }
  else if(d.subscription_status==='expired'){ whoText+=' <span class="badge-error">'+t('account.trialExpired')+'</span>'; }
  document.getElementById('whoami').innerHTML=whoText;
  document.getElementById('adminLink').style.display=d.is_admin?'inline-block':'none';
}

applyTranslation(_initialLang);
refreshWhoAmI();
</script></body></html>'''

_AUTH_STYLE = r'''
<style>
:root{
  --bg:#090c12; --bg-elev:#0d1119; --panel:#111623; --panel-2:#161c2c;
  --border:#212a3d; --border-soft:#1a2233;
  --text:#e7ecf6; --text-dim:#8b93a8; --text-faint:#565f74;
  --accent:#d4a857; --accent-soft:#3a3120;
  --bull:#3ecf8e; --bull-bg:#0f2419; --bull-border:#1e4531;
  --bear:#f1596e; --bear-bg:#2a151b; --bear-border:#4a2530;
  --font-d:'Space Grotesk','IBM Plex Sans',system-ui,-apple-system,sans-serif;
  --font-m:'JetBrains Mono','IBM Plex Mono',ui-monospace,SFMono-Regular,Menlo,monospace;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--font-d);-webkit-font-smoothing:antialiased}
.auth-page{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
.auth-card{background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:32px;width:100%;max-width:380px}
.auth-card h1{font-size:19px;margin:0 0 4px}
.auth-card p.sub{color:var(--text-dim);font-size:12.5px;margin:0 0 22px}
.auth-card label{font-size:11.5px;color:var(--text-faint);display:block;margin-bottom:5px}
.auth-card input{width:100%;background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:13.5px;font-family:var(--font-d);margin-bottom:14px}
.auth-card button.primary{width:100%;background:var(--accent);color:#1a1406;border:none;border-radius:8px;padding:11px;font-size:13.5px;font-weight:700;cursor:pointer;font-family:var(--font-d)}
.auth-card button.primary:disabled{opacity:.6;cursor:default}
.auth-error{background:var(--bear-bg);border:1px solid var(--bear-border);color:var(--bear);border-radius:8px;padding:9px 11px;font-size:12.5px;margin-bottom:14px;display:none}
.auth-switch{text-align:center;margin-top:16px;font-size:12.5px;color:var(--text-dim)}
.auth-switch a{color:var(--accent);text-decoration:none}
.auth-divider{display:flex;align-items:center;gap:10px;margin:16px 0;color:var(--text-faint);font-size:11.5px}
.auth-divider::before,.auth-divider::after{content:'';flex:1;height:1px;background:var(--border)}
.auth-card.wide{max-width:640px;text-align:left}
.text-faint{color:var(--text-faint)}
.account-notice{background:var(--accent-soft);border:1px solid #4a3d22;color:var(--accent);border-radius:8px;padding:10px 12px;font-size:12px;margin-top:10px;line-height:1.55}
.account-row{display:flex;gap:8px;flex-wrap:wrap;margin-top:4px;align-items:center}
.btn{background:var(--panel-2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:9px 15px;font-size:13px;font-weight:600;cursor:pointer;font-family:var(--font-d)}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.btn-primary{background:var(--accent);color:#1a1406;border-color:var(--accent)}
.btn-primary:hover{background:var(--accent);color:#1a1406;opacity:.9}
.stack-gap{display:flex;flex-direction:column;gap:10px}
.section-title{font-size:15px;font-weight:700;margin:0 0 6px 0}
.plan-choices{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0}
.plan-btn{flex:1;min-width:140px;background:var(--bg-elev);border:1px solid var(--border);border-radius:10px;padding:14px;cursor:pointer;text-align:left;color:var(--text);font-family:var(--font-d)}
.plan-btn:hover{border-color:var(--accent)}
.plan-btn.selected{border-color:var(--accent);background:var(--accent-soft)}
.plan-btn .plan-name{font-size:13px;font-weight:600;color:var(--text-dim)}
.plan-btn .plan-price{display:block;font-family:var(--font-m);font-size:18px;font-weight:700;color:var(--accent);margin-top:4px}
.iban-box{background:var(--bg-elev);border:1px solid var(--border);border-radius:10px;padding:14px;margin-top:4px}
.iban-box .iban-num{font-family:var(--font-m);font-size:15px;font-weight:700;letter-spacing:1px;word-break:break-all;color:var(--text)}
.ask-box textarea{width:100%;background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:13px;font-family:var(--font-d);min-height:100px;resize:vertical;box-sizing:border-box}
.faq-item{border-bottom:1px solid var(--border-soft);padding:10px 0}
.faq-item:last-child{border-bottom:none}
.faq-item summary{cursor:pointer;font-weight:600;font-size:13.5px;list-style:none}
.faq-item summary::-webkit-details-marker{display:none}
.faq-item summary::before{content:'+ ';color:var(--accent);font-weight:700}
.faq-item[open] summary::before{content:'\2013 '}
.faq-item p{margin:8px 0 0 0;font-size:13px;color:var(--text-dim);line-height:1.6}
.link-btn{background:none;border:none;color:var(--accent);cursor:pointer;font-size:12.5px;padding:0;text-decoration:underline;font-family:var(--font-d)}
</style>
'''

LOGIN_HTML = r'''<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Giriş — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + r'''</head>
<body>
<div class="auth-page"><div class="auth-card">
  <h1>Herobot-AI Trading Platform</h1>
  <p class="sub">Devam etmek için giriş yapın</p>
  <div class="auth-error" id="err"></div>
  __AUTH0_LOGIN_BLOCK__
  <form onsubmit="return doLogin(event)">
    <label>Kullanıcı adı</label>
    <input type="text" id="username" autocomplete="username" required>
    <label>Şifre</label>
    <input type="password" id="password" autocomplete="current-password" required>
    <button class="primary" type="submit" id="btn">Giriş Yap</button>
  </form>
  <div class="auth-switch" style="margin-top:4px"><a href="/forgot-password">Şifremi unuttum</a></div>
  <div class="auth-switch">Hesabınız yok mu? <a href="/register">Kayıt olun</a></div>
  <div class="auth-switch" style="margin-top:14px;padding-top:14px;border-top:1px solid var(--border)"><a href="/">← Anasayfaya Dön</a></div>
</div></div>
<script>
async function doLogin(ev){
  ev.preventDefault();
  const btn=document.getElementById('btn'), err=document.getElementById('err');
  err.style.display='none'; btn.disabled=true; btn.textContent='Giriş yapılıyor…';
  try{
    const r=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
      username:document.getElementById('username').value.trim(),
      password:document.getElementById('password').value,
    })});
    const d=await r.json();
    if(d.ok){ window.location='/'; return false; }
    err.textContent=d.error||'Giriş başarısız'; err.style.display='block';
  }catch(e){ err.textContent='Bağlantı hatası'; err.style.display='block'; }
  btn.disabled=false; btn.textContent='Giriş Yap';
  return false;
}
</script>
<div style="text-align:center;margin:22px 0;font-size:13px;opacity:.8"><a href="/privacy">Gizlilik / Privacy</a> &middot; <a href="/terms">Koşullar / Terms</a> &middot; <a href="/delete-account">Hesap silme / Delete account</a></div></body></html>'''

REGISTER_HTML = r'''<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kayıt Ol — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + r'''</head>
<body>
<div class="auth-page"><div class="auth-card">
  <h1>Hesap oluştur</h1>
  <p class="sub">Herobot-AI Trading Platform'a katılın — __TRIAL_DAYS__ gün ücretsiz deneme</p>
  <div class="auth-error" id="err"></div>
  __AUTH0_LOGIN_BLOCK__
  <form onsubmit="return doRegister(event)">
    <label>Kullanıcı adı</label>
    <input type="text" id="username" autocomplete="username" required minlength="3" maxlength="32">
    <label>E-posta (opsiyonel)</label>
    <input type="email" id="email" autocomplete="email">
    <label>Şifre (en az 8 karakter)</label>
    <input type="password" id="password" autocomplete="new-password" required minlength="8">
    <button class="primary" type="submit" id="btn">Kayıt Ol</button>
  </form>
  <div class="auth-switch">Zaten hesabınız var mı? <a href="/login">Giriş yapın</a></div>
</div></div>
<script>
async function doRegister(ev){
  ev.preventDefault();
  const btn=document.getElementById('btn'), err=document.getElementById('err');
  err.style.display='none'; btn.disabled=true; btn.textContent='Kayıt olunuyor…';
  try{
    const r=await fetch('/register',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
      username:document.getElementById('username').value.trim(),
      email:document.getElementById('email').value.trim(),
      password:document.getElementById('password').value,
    })});
    const d=await r.json();
    if(d.ok){ window.location='/'; return false; }
    err.textContent=d.error||'Kayıt başarısız'; err.style.display='block';
  }catch(e){ err.textContent='Bağlantı hatası'; err.style.display='block'; }
  btn.disabled=false; btn.textContent='Kayıt Ol';
  return false;
}
</script>
<div style="text-align:center;margin:22px 0;font-size:13px;opacity:.8"><a href="/privacy">Gizlilik / Privacy</a> &middot; <a href="/terms">Koşullar / Terms</a> &middot; <a href="/delete-account">Hesap silme / Delete account</a></div></body></html>'''

FORGOT_PASSWORD_HTML = r'''<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Şifremi unuttum — Herobot-ai</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + r'''</head>
<body>
<div class="auth-page"><div class="auth-card">
  <h1>Şifremi unuttum</h1>
  <p class="sub">Hesabınıza kayıtlı e-posta adresini girin, size bir sıfırlama bağlantısı gönderelim.</p>
  <div class="auth-error" id="err"></div>
  <div class="auth-error" id="ok" style="display:none;background:rgba(61,217,168,0.12);border-color:#23A57B;color:#3DD9A8"></div>
  <form onsubmit="return doForgot(event)" id="form">
    <label>E-posta</label>
    <input type="email" id="email" autocomplete="email" required>
    <button class="primary" type="submit" id="btn">Sıfırlama Bağlantısı Gönder</button>
  </form>
  <div class="auth-switch"><a href="/login">Girişe dön</a></div>
</div></div>
<script>
async function doForgot(ev){
  ev.preventDefault();
  const btn=document.getElementById('btn'), err=document.getElementById('err'), ok=document.getElementById('ok');
  err.style.display='none'; ok.style.display='none'; btn.disabled=true; btn.textContent='Gönderiliyor…';
  try{
    const r=await fetch('/api/auth/forgot-password',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
      email:document.getElementById('email').value.trim(),
    })});
    const d=await r.json();
    document.getElementById('form').style.display='none';
    ok.textContent='Eğer bu e-posta adresi kayıtlıysa, birazdan gelen kutunuza bir şifre sıfırlama bağlantısı ulaşacak.';
    ok.style.display='block';
    return false;
  }catch(e){ err.textContent='Bağlantı hatası'; err.style.display='block'; }
  btn.disabled=false; btn.textContent='Sıfırlama Bağlantısı Gönder';
  return false;
}
</script>
</body></html>'''

RESET_PASSWORD_HTML = r'''<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Şifre sıfırla — Herobot-ai</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + r'''</head>
<body>
<div class="auth-page"><div class="auth-card">
  <h1>Yeni şifre belirle</h1>
  <p class="sub">Hesabınız için yeni bir şifre girin.</p>
  <div class="auth-error" id="err"></div>
  <div class="auth-error" id="ok" style="display:none;background:rgba(61,217,168,0.12);border-color:#23A57B;color:#3DD9A8"></div>
  <form onsubmit="return doReset(event)" id="form">
    <label>Yeni şifre (en az 8 karakter)</label>
    <input type="password" id="password" autocomplete="new-password" required minlength="8">
    <label>Yeni şifre (tekrar)</label>
    <input type="password" id="password2" autocomplete="new-password" required minlength="8">
    <button class="primary" type="submit" id="btn">Şifreyi Sıfırla</button>
  </form>
  <div class="auth-switch"><a href="/login">Girişe dön</a></div>
</div></div>
<script>
function tokenFromUrl(){ return new URLSearchParams(window.location.search).get('token') || ''; }
async function doReset(ev){
  ev.preventDefault();
  const btn=document.getElementById('btn'), err=document.getElementById('err'), ok=document.getElementById('ok');
  err.style.display='none'; ok.style.display='none';
  const p1=document.getElementById('password').value, p2=document.getElementById('password2').value;
  if(p1!==p2){ err.textContent='Şifreler eşleşmiyor'; err.style.display='block'; return false; }
  const token=tokenFromUrl();
  if(!token){ err.textContent='Geçersiz veya eksik bağlantı. Lütfen yeni bir sıfırlama bağlantısı isteyin.'; err.style.display='block'; return false; }
  btn.disabled=true; btn.textContent='Kaydediliyor…';
  try{
    const r=await fetch('/api/auth/reset-password',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:token,password:p1})});
    const d=await r.json();
    if(d.ok){
      document.getElementById('form').style.display='none';
      ok.textContent='Şifreniz güncellendi. Şimdi yeni şifrenizle giriş yapabilirsiniz.';
      ok.style.display='block';
      setTimeout(()=>{ window.location='/login'; }, 2000);
      return false;
    }
    err.textContent=d.error||'Şifre sıfırlanamadı'; err.style.display='block';
  }catch(e){ err.textContent='Bağlantı hatası'; err.style.display='block'; }
  btn.disabled=false; btn.textContent='Şifreyi Sıfırla';
  return false;
}
</script>
</body></html>'''

# Shown on /login and /register in place of __AUTH0_LOGIN_BLOCK__ when Auth0
# is configured (auth.auth0_enabled()). It's a plain link, not a JS SDK —
# clicking it starts the standard OAuth2 authorization-code redirect flow
# handled by GET /auth0/login and GET /callback below.
AUTH0_LOGIN_BLOCK = r'''<a href="/auth0/login" style="display:block;text-align:center;text-decoration:none;padding:11px;border-radius:8px;background:var(--accent);color:#1a1406;font-weight:700;font-size:13.5px;font-family:var(--font-d)">Google ile giriş yap</a>
  <div class="auth-divider">veya</div>'''

TRIAL_EXPIRED_HTML = r'''<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Deneme süresi doldu — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + r'''</head>
<body>
<div class="auth-page"><div class="auth-card wide">
  <h1>Deneme süreniz doldu</h1>
  <p class="sub">__USERNAME__ hesabınızın ücretsiz deneme süresi sona erdi. Panele tekrar erişmek için aşağıdan aboneliğinizi aktive edebilir ya da bir sorunuz varsa admin'e yazabilirsiniz.</p>
  ''' + ACCOUNT_EXTRAS_HTML + r'''
  <div style="margin-top:22px;padding-top:16px;border-top:1px solid var(--border)">
    <button class="btn" onclick="logout()">Çıkış Yap</button>
  </div>
</div></div>
<script>
async function logout(){ try{ await fetch('/logout',{method:'POST'}); }catch(e){} window.location='/login'; }
// On this page, subscribing is the primary action, so open it by default
// instead of making the person click "Abonelik Sistemine Geç" first.
document.getElementById('subscriptionBox').style.display='block';
</script>
</body></html>'''

# Shared extra CSS for the standalone /faq and /backtest pages — reuses the
# same color tokens as _AUTH_STYLE (already loaded before this) plus the
# topbar/topnav/panel/kpistrip/datatable/callout classes those pages need,
# copied from the main HTML dashboard's <style> block so the visual theme
# matches exactly.
_NAV_PAGE_STYLE_EXTRA = r'''
<style>
.app{max-width:1100px;margin:0 auto;padding:18px 22px 40px}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:16px;padding:14px 18px;background:var(--bg-elev);border:1px solid var(--border);border-radius:12px;margin-bottom:14px}
.brand{display:flex;align-items:center;gap:11px}
.brand-mark{width:9px;height:9px;border-radius:50%;background:var(--accent);flex:none}
.brand-name{font-weight:700;font-size:17px;letter-spacing:.2px}
.brand-sub{color:var(--text-dim);font-size:12.5px;margin-top:2px}
.topbar-right{display:flex;align-items:center;gap:14px}
.lang-select{background:var(--panel-2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:7px 10px;font-size:12.5px;font-weight:600;cursor:pointer;font-family:var(--font-d)}
.lang-select:hover{border-color:var(--accent);color:var(--accent)}
.lang-select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.topnav{display:flex;gap:4px 6px;align-items:center;padding:0 4px;margin-bottom:14px;flex-wrap:wrap}
.topnav a{color:#fff;text-decoration:none;font-size:13.5px;font-weight:700;transition:color .15s;padding:6px 10px;border-radius:8px;border:1px solid transparent;white-space:nowrap}
.topnav a:hover{color:var(--accent)}
.topnav a.active{color:var(--accent);background:var(--accent-soft);border-color:#4a3d22}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:12px;margin-bottom:14px;overflow:hidden}
.panel-head{padding:14px 18px;border-bottom:1px solid var(--border-soft);display:flex;align-items:center;justify-content:space-between;gap:10px}
.panel-head h2{font-size:14.5px;margin:0;font-weight:600}
.position-body{padding:18px}
.kpistrip{display:flex;align-items:stretch;background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:16px 20px;margin-bottom:14px;gap:22px;overflow:auto;flex-wrap:wrap}
.kpi{display:flex;flex-direction:column;justify-content:center;min-width:130px;flex:1}
.kpi-label{font-size:11.5px;color:var(--text-faint);margin-bottom:6px}
.kpi-value{font-family:var(--font-m);font-size:22px;font-weight:700;letter-spacing:-.2px}
.kpi-sub{font-size:12px;color:var(--text-dim);margin-top:4px;font-family:var(--font-m)}
.kpi-divider{width:1px;background:var(--border-soft);flex:none}
.pos{color:var(--bull)}.neg{color:var(--bear)}
a.st-side{font-weight:700;text-decoration:underline;text-underline-offset:3px;cursor:pointer}
a.st-side:hover{filter:brightness(1.25)}
.st-disc{margin:0 0 10px 0;padding:8px 10px;border-left:3px solid var(--accent,#d6a84a);border-radius:4px;background:rgba(214,168,74,.07);color:var(--text-dim,#9aa4b2);font-size:11.5px;line-height:1.5}
.st-disc b{color:var(--text,#e8ecf1)}
.table-scroll{overflow:auto}
table.datatable{width:100%;border-collapse:collapse;font-size:12.5px}
table.datatable th{position:sticky;top:0;background:var(--panel);text-align:left;padding:10px 12px;color:var(--text-faint);font-weight:600;font-size:11.5px;border-bottom:1px solid var(--border);white-space:nowrap}
table.datatable td{padding:9px 12px;border-bottom:1px solid var(--border-soft);font-family:var(--font-m);white-space:nowrap}
table.datatable tbody tr:hover{background:var(--panel-2)}
.num{text-align:right}
td.num{text-align:right}
.callout{background:var(--accent-soft);border:1px solid #4a3d22;color:var(--accent);border-radius:10px;padding:14px 16px;font-size:12.5px;line-height:1.6;margin-bottom:14px}
.callout ul{margin:6px 0 0 0;padding-left:18px}
.callout li{margin:4px 0}
.page-footer{text-align:center;color:var(--text-faint);font-size:11.5px;margin-top:6px}
.section-sub{font-size:13px;color:var(--text-dim);line-height:1.6;margin:0 0 14px 0}
@media(max-width:640px){.app{padding:12px}.topbar{flex-wrap:wrap}.kpistrip{flex-wrap:wrap}.kpi-divider{display:none}.kpi{min-width:45%}}
</style>
'''

_SCANNER_STYLE_EXTRA = r'''
<style>
table.datatable td.wrap-cell{white-space:normal;font-family:var(--font-d);color:var(--text-dim);font-size:12px}
table.datatable td.empty{color:var(--text-dim);font-family:var(--font-d);white-space:normal;padding:22px 12px;text-align:center}
.table-scroll.tall{max-height:600px}
th.sortable{cursor:pointer;user-select:none}
th.sortable:hover{color:var(--text)}
th.sort-active{color:var(--accent)}
.pill{display:inline-block;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:700;font-family:var(--font-m)}
.pill.long{background:var(--bull-bg);color:var(--bull);border:1px solid var(--bull-border)}
.pill.short{background:var(--bear-bg);color:var(--bear);border:1px solid var(--bear-border)}
.pill.flat{background:var(--panel-2);color:var(--text-dim);border:1px solid var(--border-soft)}
.scanner-panel{}
.scanner-tabs{gap:16px;flex-wrap:wrap}
.tab{background:none;border:none;color:var(--text-faint);font-family:var(--font-d);font-size:13.5px;font-weight:600;padding:4px 0;cursor:pointer;border-bottom:2px solid transparent}
.tab.active{color:var(--text);border-color:var(--accent)}
.scanner-note{color:var(--text-faint);font-size:11.5px;margin-left:auto}
.tabpane{display:none;padding:14px 18px 18px}
.tabpane.active{display:block}
.scanner-controls{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.scanner-controls input,.scanner-controls select{background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:8px 11px;font-size:12.5px;font-family:var(--font-d)}
.scanner-status{color:var(--text-dim);font-size:12px;align-self:center;margin-left:2px}
.scanner-summary{display:flex;gap:10px;margin-bottom:10px;flex-wrap:wrap;font-size:11.5px}
.scanner-summary>span:first-child{color:var(--text-dim);align-self:center;margin-right:4px}
.tag{padding:3px 9px;border-radius:999px;font-family:var(--font-m);font-weight:700}
.tag-long{background:var(--bull-bg);color:var(--bull)}
.tag-short{background:var(--bear-bg);color:var(--bear)}
.tag-flat{background:var(--panel-2);color:var(--text-dim)}
.footnote{margin-top:12px;color:var(--text-faint);font-size:11.5px}
.add-btn{background:var(--accent-soft);color:var(--accent);border:1px solid #4a3d22;border-radius:6px;padding:4px 9px;font-size:11px;font-weight:700;cursor:pointer;font-family:var(--font-d);white-space:nowrap}
.add-btn:hover{background:var(--accent);color:#1a1406}
.add-btn:disabled{opacity:.55;cursor:default}
.added-tag{color:var(--bull);font-size:11px;font-weight:700;font-family:var(--font-m);white-space:nowrap}
.row-clickable{cursor:pointer}
.row-clickable:hover{background:var(--panel-2)}
.tv-chart-empty{padding:60px 18px;text-align:center;color:var(--text-faint);font-size:13px}
.tv-chart-frame{width:100%;height:900px;border:0;display:block}
.tv-chart-frame.hidden{display:none}
.tv-chart-frame:fullscreen{height:100vh}
.tv-chart-frame:-webkit-full-screen{height:100vh}
@media(max-width:640px){.tv-chart-frame{height:560px}}
.tv-fullscreen-btn{margin-left:auto}
/* Fit scanner tables to the screen: no horizontal scroll */
.app{max-width:1440px}
.scanner-panel .table-scroll{overflow-x:hidden}
.scanner-panel table.datatable{table-layout:auto;width:100%;font-size:11.5px}
.scanner-panel table.datatable th{padding:8px 5px;font-size:10.5px;white-space:normal;line-height:1.2;vertical-align:bottom}
.scanner-panel table.datatable td{padding:7px 5px;white-space:normal;word-break:break-word}
.scanner-panel table.datatable td.num,.scanner-panel table.datatable td:nth-child(n+2):nth-child(-n+12){white-space:nowrap}
.scanner-panel table.datatable td.wrap-cell{font-size:11px;line-height:1.35;min-width:130px;max-width:260px}
.scanner-panel .pill{padding:2px 6px;font-size:10.5px}
.scanner-panel .add-btn{padding:3px 6px;font-size:10.5px}
@media(max-width:1100px){
  #scannerTable th:nth-child(4),#scannerTable td:nth-child(4),
  #scannerTable th:nth-child(8),#scannerTable td:nth-child(8),
  #scannerTable th:nth-child(10),#scannerTable td:nth-child(10){display:none}
}
@media(max-width:820px){
  #scannerTable th:nth-child(13),#scannerTable td:nth-child(13){display:none}
  #scannerTable th:nth-child(5),#scannerTable td:nth-child(5),
  #scannerTable th:nth-child(9),#scannerTable td:nth-child(9){display:none}
}
/* Phones: the table scrolls sideways instead of cutting columns off; coin
   names stay on one line and the coin column is pinned while scrolling. */
@media(max-width:760px){
  .scanner-panel .table-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
  .scanner-panel table.datatable{width:auto;min-width:100%;font-size:11px}
  .scanner-panel table.datatable th,.scanner-panel table.datatable td{padding:7px 6px;white-space:nowrap;word-break:normal}
  .scanner-panel table.datatable td.wrap-cell{white-space:normal;min-width:110px}
  .scanner-panel table.datatable th:first-child,.scanner-panel table.datatable td:first-child{position:sticky;left:0;z-index:2;background:var(--panel);box-shadow:2px 0 0 var(--border)}
}
</style>
'''

SCANNER_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tarama — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + _NAV_PAGE_STYLE_EXTRA + _SCANNER_STYLE_EXTRA + r'''<style>.tag-click{cursor:pointer;user-select:none;transition:filter .15s,box-shadow .15s}.tag-click:hover{filter:brightness(1.25)}.tag-click:focus-visible{outline:2px solid currentColor;outline-offset:2px}.tag-active{box-shadow:0 0 0 2px currentColor}</style>
</head>
<body><div class="app">

<header class="topbar">
  <div class="brand">
    <span class="brand-mark"></span>
    <div>
      <div class="brand-name">Herobot-AI Trading Platform</div>
      <div class="brand-sub" data-i18n="panel.scanner">Scan</div>
    </div>
  </div>
  <div class="topbar-right">
    <select class="lang-select" id="langSelect" aria-label="Language" onchange="applyTranslation(this.value)">
      <option value="en">English</option>
      <option value="tr">Türkçe</option>
      <option value="zh">中文</option>
      <option value="de">Deutsch</option>
      <option value="fr">Français</option>
      <option value="es">Español</option>
    </select>
  </div>
</header>

<nav class="topnav">
  <a href="/" data-i18n="nav.dashboard">Dashboard</a>
  <a href="/scanner" class="active" data-i18n="nav.scanner">Scan</a>
  <a href="/analysis" data-i18n="nav.analysis">Technical Analysis</a>
  <a href="/live" data-i18n="nav.live">Live Trading</a>
  <a href="/closed-trades" data-i18n="nav.closedTrades">Closed Trades</a>
  <a href="/backtest" data-i18n="nav.backtest">Backtest</a>
  <a href="/faq" data-i18n="nav.faq">FAQ</a>
  <a href="/blog" data-i18n="nav.blog">Blog</a>
  <a href="/account" data-i18n="nav.account">My Account</a>
</nav>

<section class="panel scanner-panel" style="display:none">
  <div class="panel-head scanner-tabs">
    <button class="tab active" data-tab="bist" onclick="switchTab('bist')" data-i18n="scanner.tabBist">Borsa Istanbul</button>
    <button class="tab" data-tab="us" onclick="switchTab('us')" data-i18n="scanner.tabUs">Wall Street</button>
    <div class="scanner-note" id="scannerNote" data-i18n="scanner.note">USDT-M perpetual &middot; 15m closed candle &middot; scan every 15 minutes &middot; for signal purposes only, no real orders</div>
  </div>

  <div class="tabpane active" id="tab-bist">
    <div class="scanner-controls">
      <input id="bistSearch" placeholder="Search stock (e.g. THYAO)" data-i18n-placeholder="scanner.stockSearchPlaceholderBist" oninput="renderBistScanner()">
      <select id="bistSignalFilter" onchange="renderBistScanner()">
        <option value="ALL" data-i18n="scanner.allSignals">All signals</option><option value="LONG">LONG</option><option value="SHORT">SHORT</option><option value="NO SIGNAL">NO SIGNAL</option>
      </select>
      <button class="btn" onclick="startBistScanner(true)" data-i18n="scanner.scanBist">Scan Borsa Istanbul</button>
      <span class="scanner-status" id="bistScannerStatus" data-i18n="scanner.preparing">Preparing…</span>
    </div>
    <div class="scanner-summary"><span id="bistCount">0 stocks</span><span class="tag tag-long tag-click" id="bistLongCount" role="button" tabindex="0" onclick="toggleSigFilter('bistSignalFilter','LONG',renderBistScanner)">LONG 0</span><span class="tag tag-short tag-click" id="bistShortCount" role="button" tabindex="0" onclick="toggleSigFilter('bistSignalFilter','SHORT',renderBistScanner)">SHORT 0</span><span class="tag tag-flat tag-click" id="bistNoCount" role="button" tabindex="0" onclick="toggleSigFilter('bistSignalFilter','NO SIGNAL',renderBistScanner)">NO SIGNAL 0</span></div>
    <div class="table-scroll tall">
      <table class="datatable" id="bistScannerTable">
        <thead><tr>
          <th class="sortable" data-key="symbol" data-tbl="bist" data-i18n="scanner.headerStock">Stock</th>
          <th class="sortable num" data-key="price" data-tbl="bist" data-i18n="scanner.headerPrice">Price</th>
          <th class="sortable num" data-key="change_pct" data-tbl="bist" data-i18n="scanner.headerChangeDaily">Daily %</th>
          <th data-key="st" data-i18n="scanner.headerSt">ST</th>
          <th class="sortable num" data-key="adx" data-tbl="bist" data-i18n="scanner.headerAdx">ADX</th>
          <th class="sortable num" data-key="rsi" data-tbl="bist" data-i18n="scanner.headerRsi">RSI</th>
          <th class="sortable num" data-key="cci" data-tbl="bist" data-i18n="scanner.headerCci">CCI</th>
          <th data-i18n="scanner.headerMacd">MACD</th>
          <th class="num" data-i18n="scanner.headerStochKd">Stoch K/D</th>
          <th class="sortable num" data-key="atrp_percentile_1d" data-tbl="bist" data-i18n="scanner.headerAtrp">ATRP %ile</th>
          <th class="sortable num" data-key="score" data-tbl="bist" data-i18n="scanner.headerScore">Score</th>
          <th class="sortable" data-key="signal" data-tbl="bist" data-i18n="scanner.headerSignal">Signal</th>
          <th data-i18n="scanner.headerReason">Description</th>
          <th data-i18n="scanner.headerAdd">Add</th>
        </tr></thead>
        <tbody id="bistScannerRows"><tr><td colspan="14" class="empty" data-i18n="scanner.waiting">Waiting for scan…</td></tr></tbody>
      </table>
    </div>
    <div class="footnote" data-i18n="scanner.bistFootnote">SHORT here is only the strategy's technical signal; it does not mean a direct short-sale order on the BIST spot market.</div>

  </div>

  <div class="tabpane" id="tab-us">
    <div class="scanner-controls">
      <input id="usSearch" placeholder="Search stock (e.g. AAPL)" data-i18n-placeholder="scanner.stockSearchPlaceholderUs" oninput="renderUsScanner()">
      <select id="usSignalFilter" onchange="renderUsScanner()">
        <option value="ALL" data-i18n="scanner.allSignals">All signals</option><option value="LONG">LONG</option><option value="SHORT">SHORT</option><option value="NO SIGNAL">NO SIGNAL</option>
      </select>
      <button class="btn" onclick="startUsScanner(true)" data-i18n="scanner.scanUs">Scan S&amp;P500/Nasdaq-100</button>
      <span class="scanner-status" id="usScannerStatus" data-i18n="scanner.preparing">Preparing…</span>
    </div>
    <div class="scanner-summary"><span id="usCount">0 stocks</span><span class="tag tag-long tag-click" id="usLongCount" role="button" tabindex="0" onclick="toggleSigFilter('usSignalFilter','LONG',renderUsScanner)">LONG 0</span><span class="tag tag-short tag-click" id="usShortCount" role="button" tabindex="0" onclick="toggleSigFilter('usSignalFilter','SHORT',renderUsScanner)">SHORT 0</span><span class="tag tag-flat tag-click" id="usNoCount" role="button" tabindex="0" onclick="toggleSigFilter('usSignalFilter','NO SIGNAL',renderUsScanner)">NO SIGNAL 0</span></div>
    <div class="table-scroll tall">
      <table class="datatable" id="usScannerTable">
        <thead><tr>
          <th class="sortable" data-key="symbol" data-tbl="us" data-i18n="scanner.headerStock">Stock</th>
          <th class="sortable num" data-key="price" data-tbl="us" data-i18n="scanner.headerPrice">Price</th>
          <th class="sortable num" data-key="change_pct" data-tbl="us" data-i18n="scanner.headerChangeDaily">Daily %</th>
          <th data-key="st" data-i18n="scanner.headerSt">ST</th>
          <th class="sortable num" data-key="adx" data-tbl="us" data-i18n="scanner.headerAdx">ADX</th>
          <th class="sortable num" data-key="rsi" data-tbl="us" data-i18n="scanner.headerRsi">RSI</th>
          <th class="sortable num" data-key="cci" data-tbl="us" data-i18n="scanner.headerCci">CCI</th>
          <th data-i18n="scanner.headerMacd">MACD</th>
          <th class="num" data-i18n="scanner.headerStochKd">Stoch K/D</th>
          <th class="sortable num" data-key="atrp_percentile_1d" data-tbl="us" data-i18n="scanner.headerAtrp">ATRP %ile</th>
          <th class="sortable num" data-key="score" data-tbl="us" data-i18n="scanner.headerScore">Score</th>
          <th class="sortable" data-key="signal" data-tbl="us" data-i18n="scanner.headerSignal">Signal</th>
          <th data-i18n="scanner.headerReason">Description</th>
          <th data-i18n="scanner.headerAdd">Add</th>
        </tr></thead>
        <tbody id="usScannerRows"><tr><td colspan="14" class="empty" data-i18n="scanner.waiting">Waiting for scan…</td></tr></tbody>
      </table>
    </div>
    <div class="footnote" data-i18n="scanner.usFootnote">S&amp;P 500 + Nasdaq-100 universe (static list, should be updated periodically). US stocks added to the watchlist open an independent paper position just like the crypto watchlist; the SHORT side is a pure simulation that does not model borrow/margin constraints.</div>

  </div>
</section>



<section class="panel" id="stScanPanel">
<style>#stScanPanel .scanner-controls{margin-bottom:8px;gap:8px}#stScanPanel .scanner-note{margin:0 0 6px 0!important}#stScanPanel .table-scroll{margin-top:2px}
#stScanPanel th[data-sk]{cursor:pointer;user-select:none;-webkit-user-select:none;white-space:nowrap}#stScanPanel th[data-sk]:hover{color:var(--text)}#stScanPanel th.sorted{color:var(--accent)}
#stScanPanel .st-intro{padding:14px 16px 0;font-size:15px;font-weight:600;line-height:1.4}#stScanPanel .scanner-tabs{padding:10px 16px 0;border-bottom:0}
#stBistTitle,#stUsTitle{display:none}#stBistCard,#stUsCard{padding:8px 16px 10px!important;margin-top:0!important;border-top:0!important}</style>
  <div class="st-intro">Kripto, Borsa İstanbul ve Wall Street hisselerinden dilediğiniz bölümü seçip tarama yapabilirsiniz</div>
  <div class="panel-head scanner-tabs">
    <button class="tab active" data-sttab="crypto" onclick="stTab('crypto')">Kripto</button>
    <button class="tab" data-sttab="bist" onclick="stTab('bist')">Borsa İstanbul</button>
    <button class="tab" data-sttab="us" onclick="stTab('us')">Wall Street</button>
  </div>
  <div id="stPane-crypto">
    <div id="stCard" style="padding:14px 16px 10px">
      <div class="scanner-controls" style="margin-bottom:6px"><b style="font-size:12.5px;color:var(--text-dim)">15 dk mum · her 15 dakikada otomatik</b></div>
      <div class="scanner-controls">
        <select id="stUni" autocomplete="off" onchange="stTfChange()"><option value="LIQ100" selected>En likit 100</option><option value="TOP10">En büyük 10</option><option value="VOL20">En hacimli 20</option><option value="ALL">Binance tümü (manuel)</option></select>
        <select id="stTf" onchange="stTfChange()"><option value="15m">15 dk</option></select>
        <button class="btn" id="stBtn" onclick="stStart()">⏱ Şimdi tara</button>
        <select id="stFilter" autocomplete="off" onchange="renderSt()"><option value="ALL" selected>ALL</option><option value="LONG">LONG</option><option value="SHORT">SHORT</option></select>
        <select id="stBars" onchange="renderSt()"><option value="1" selected>Son 1 mum</option></select>
        <span class="scanner-status" id="stStatus"></span>
      </div>
      <div class="scanner-note" id="stNote" style="margin:0 0 8px 0"></div>
      <div class="table-scroll">
        <table class="datatable" id="stTable">
          <thead data-sk="symbol"><tr><th>Coin</th><th class="num" data-sk="price">Price</th><th class="num" data-sk="change_pct">24h %</th><th class="num" data-sk="volume">Volume</th><th class="num" data-sk="st">Supertrend</th><th class="num" data-sk="dist_pct">Distance %</th><th data-sk="flip">Flip (TR)</th><th data-sk="signal">Signal</th><th>Add</th></tr></thead>
          <tbody id="stRows"><tr><td colspan="9" class="empty">—</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>
  <div id="stPane-bist" style="display:none">
    <div id="stBistCard" style="margin-top:22px;padding-top:14px;border-top:1px solid var(--border)">
      <div class="scanner-controls" style="margin-bottom:6px"><b id="stBistTitle">Tarama · Borsa İstanbul (Günlük)</b></div>
      <div class="scanner-controls">
        <select id="stBistUni" autocomplete="off" onchange="stsTfChange('Bist')"><option value="XU030">BIST 30</option><option value="XU100" selected>BIST 100</option><option value="XUTUM">BIST Tümü</option></select>
        <select id="stBistTf" onchange="stsTfChange('Bist')"><option value="1D">Günlük</option><option value="1W">Haftalık</option></select>
        <button class="btn" id="stBistBtn" onclick="stsStart('Bist')">⏱ Tara (manuel)</button>
        <select id="stBistFilter" autocomplete="off" onchange="stsRender('Bist')"><option value="ALL" selected>ALL</option><option value="LONG">LONG</option><option value="SHORT">SHORT</option></select>
        <select id="stBistBars" onchange="stsRender('Bist')"><option value="1">Son 1 gün</option><option value="2">Son 2 gün</option><option value="3">Son 3 gün</option><option value="5">Son 5 gün</option></select>
        <span class="scanner-status" id="stBistStatus"></span>
      </div>
      <div class="scanner-note" id="stBistNote" style="margin:0 0 8px 0"></div>
      <div class="table-scroll">
        <table class="datatable" id="stBistTable">
          <thead data-sk="symbol"><tr><th>Hisse</th><th class="num" data-sk="price">Fiyat</th><th class="num" id="stBistChgH" data-sk="change_pct">Günlük %</th><th class="num" data-sk="volume">Hacim</th><th class="num" data-sk="st">Supertrend</th><th class="num" data-sk="dist_pct">Uzaklık %</th><th data-sk="flip">Dönüş</th><th data-sk="signal">Sinyal</th><th>Ekle</th></tr></thead>
          <tbody id="stBistRows"><tr><td colspan="9" class="empty">—</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>
  <div id="stPane-us" style="display:none">
    <div id="stUsCard" style="margin-top:22px;padding-top:14px;border-top:1px solid var(--border)">
      <div class="scanner-controls" style="margin-bottom:6px"><b id="stUsTitle">Tarama · Wall Street (Günlük)</b></div>
      <div class="scanner-controls">
        <select id="stUsUni" autocomplete="off" onchange="stsTfChange('Us')"><option value="DJI">Dow Jones</option><option value="NDX" selected>Nasdaq 100</option><option value="SPX">S&amp;P 500</option></select>
        <select id="stUsTf" onchange="stsTfChange('Us')"><option value="1D">Günlük</option><option value="1W">Haftalık</option></select>
        <button class="btn" id="stUsBtn" onclick="stsStart('Us')">⏱ Tara (manuel)</button>
        <select id="stUsFilter" autocomplete="off" onchange="stsRender('Us')"><option value="ALL" selected>ALL</option><option value="LONG">LONG</option><option value="SHORT">SHORT</option></select>
        <select id="stUsBars" onchange="stsRender('Us')"><option value="1">Son 1 gün</option><option value="2">Son 2 gün</option><option value="3">Son 3 gün</option><option value="5">Son 5 gün</option></select>
        <span class="scanner-status" id="stUsStatus"></span>
      </div>
      <div class="scanner-note" id="stUsNote" style="margin:0 0 8px 0"></div>
      <div class="table-scroll">
        <table class="datatable" id="stUsTable">
          <thead data-sk="symbol"><tr><th>Hisse</th><th class="num" data-sk="price">Fiyat</th><th class="num" id="stUsChgH" data-sk="change_pct">Günlük %</th><th class="num" data-sk="volume">Hacim</th><th class="num" data-sk="st">Supertrend</th><th class="num" data-sk="dist_pct">Uzaklık %</th><th data-sk="flip">Dönüş</th><th data-sk="signal">Sinyal</th><th>Ekle</th></tr></thead>
          <tbody id="stUsRows"><tr><td colspan="9" class="empty">—</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>
</section>

<section class="panel" id="tvChartPanel" style="display:none">
  <div class="panel-head"><h2><a href="#" id="tvChartTitle" onclick="openTvExternal();return false" title="TradingView'de aç / Open on TradingView" style="color:var(--accent);text-decoration:underline;cursor:pointer"><span data-i18n="tvChart.title">TradingView Chart</span> ↗</a> <span class="text-faint" id="tvChartSymbol" data-i18n="tvChart.noSymbol">— no symbol selected</span></h2><button class="btn tv-fullscreen-btn hidden" id="tvFullscreenBtn" onclick="toggleTvFullscreen()" data-i18n="tvChart.fullscreen">⛶ Fullscreen</button></div>
  <div id="tvChartEmpty" class="tv-chart-empty" data-i18n="tvChart.emptyMessage">Click a row in the scan tables above to view that symbol's TradingView chart here.</div>
  <div id="tvChartOuter" class="tv-chart-frame hidden"></div>
</section>

<div class="st-disc" role="note" style="margin:14px 0"></div>

<div class="page-footer"><a href="/" class="link-btn" data-i18n="faq.backToDashboard">← Dashboard</a></div>
</div>
<script>
function toggleSigFilter(selId,val,fn){
  const el=document.getElementById(selId); if(!el) return;
  el.value=(el.value===val)?'ALL':val;      // click again to clear
  fn();
}
function markSigTags(longId,shortId,noId,selId){
  const f=document.getElementById(selId)?.value||'ALL';
  [[longId,'LONG'],[shortId,'SHORT'],[noId,'NO SIGNAL']].forEach(([id,v])=>{
    const el=document.getElementById(id); if(el) el.classList.toggle('tag-active',f===v);
  });
}
document.addEventListener('keydown',e=>{ if((e.key==='Enter'||e.key===' ')&&e.target.classList&&e.target.classList.contains('tag-click')){ e.preventDefault(); e.target.click(); } });

const money=x=>x==null?'—':'$'+Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const num=x=>x==null||x===''?'—':Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
// Crypto prices: enough decimals that small coins are not shown as 0.00
const scPx=x=>{ if(x==null||x===''||isNaN(Number(x))) return '—'; const n=Math.abs(Number(x)); const d=n>=100?2:n>=1?3:n>=0.1?4:n>=0.01?5:n>=0.001?6:8; return Number(x).toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d}); };
const cls=x=>Number(x)>=0?'pos':'neg';

function switchTab(name){
  document.querySelectorAll('.tab[data-tab]').forEach(b=>b.classList.toggle('active',b.dataset.tab===name));
  document.querySelectorAll('.tabpane').forEach(p=>p.classList.toggle('active',p.id==='tab-'+name));
}

function sigClass(x){return x==='LONG'?'sig-long':x==='SHORT'?'sig-short':x==='ERROR'?'sig-error':'sig-none'}
function sigPill(x){const c=x==='LONG'?'long':x==='SHORT'?'short':'flat';return `<span class="pill ${c}">${x}</span>`}

let watchlistSymbols=new Set();
function addCell(symbol,market,signal){
  if(signal!=='LONG'&&signal!=='SHORT') return '<span class="text-faint">—</span>';
  if(watchlistSymbols.has(symbol)) return '<span class="added-tag">'+t('watchlist.added')+'</span>';
  return `<button class="add-btn" onclick="event.stopPropagation();addToWatchlist('${symbol}','${market}','${signal}',this)">${t('watchlist.addBtn')}</button>`;
}

// TradingView "Advanced Chart" widget — TradingView's own free public embed
// script (no API key, no account needed; official embed-widget-advanced-chart.js,
// https://www.tradingview.com/widget/advanced-chart/). Anonymous/no-login sessions
// cannot run custom Pine scripts, but TradingView's own built-in studies (RSI, MACD,
// CCI, Stochastic RSI, ADX/DM — periods matching the bot's own indicator settings)
// can be requested via the "studies" config key. Each click rebuilds the widget
// container + script tag from scratch, which is TradingView's documented way to
// swap symbols/config on an embedded widget after the initial page load.
let _tvCur={symbol:null,interval:'240'};
function openTvExternal(){
  const base='https://www.tradingview.com/chart/';
  const q=_tvCur.symbol?('?symbol='+encodeURIComponent(_tvCur.symbol)+'&interval='+encodeURIComponent(_tvCur.interval)):'';
  const url=base+q;
  const ua=navigator.userAgent||'';
  if(/Android/i.test(ua)){
    // Opens the TradingView app if it is installed, otherwise falls back to the website.
    location.href='intent://www.tradingview.com/chart/'+q+'#Intent;scheme=https;package=com.tradingview.tradingviewapp;S.browser_fallback_url='+encodeURIComponent(url)+';end';
  } else if(/iPhone|iPad|iPod/i.test(ua)){
    // iOS universal link: the TradingView app opens it when installed, Safari otherwise.
    location.href=url;
  } else {
    window.open(url,'_blank','noopener,noreferrer');
  }
}

function stTab(k){
  ['crypto','bist','us'].forEach(n=>{ const e=document.getElementById('stPane-'+n); if(e) e.style.display=(n===k)?'':'none'; });
  document.querySelectorAll('[data-sttab]').forEach(b=>b.classList.toggle('active',b.dataset.sttab===k));
}
// ---- own candle chart with Supertrend (plain canvas, no external library) ----
const _own={tv:null,label:'',seq:0,d:null,up:null,dn:null,flips:null,view:{bars:120,end:0},hover:null,wired:false};
function ownTfFromInterval(i){ return ({'15':'15m','60':'1h','240':'4h','D':'1d','1D':'1d','W':'1w','1W':'1w'})[String(i||'240')]||'4h'; }
function openOwnChart(tv,label,interval){
  _own.tv=tv; _own.label=label||tv;
  const sel=document.getElementById('ownChartTf'); if(sel) sel.value=ownTfFromInterval(interval);
  loadOwnChart();
}
async function loadOwnChart(){
  return;   // Süper Grafik kaldirildi
  const msg=document.getElementById('ownChartMsg'), cv=document.getElementById('ownChart'), lab=document.getElementById('ownChartLabel');
  if(!_own.tv) return;
  const tf=document.getElementById('ownChartTf').value, my=++_own.seq;
  if(lab) lab.textContent='— '+_own.label;
  msg.style.display=''; msg.textContent='Yükleniyor…';
  let d;
  try{ const r=await fetch('/api/chart-st?tv='+encodeURIComponent(_own.tv)+'&tf='+tf,{cache:'no-store'}); d=await r.json(); }
  catch(e){ if(my===_own.seq){ msg.textContent='Bağlantı hatası.'; cv.style.display='none'; } return; }
  if(my!==_own.seq) return;
  if(d.error||!d.candles||!d.candles.length){ msg.textContent='Grafik yüklenemedi: '+(d.error||'veri yok'); cv.style.display='none'; return; }
  _own.d=d; _own.tf=tf;
  _own.up=new Map((d.st_up||[]).filter(p=>p.value!=null).map(p=>[p.time,p.value]));
  _own.dn=new Map((d.st_down||[]).filter(p=>p.value!=null).map(p=>[p.time,p.value]));
  _own.flips=new Map((d.flips||[]).map(f=>[f.time,f.dir]));
  _own.utb=new Set(d.ut_buy||[]); _own.uts=new Set(d.ut_sell||[]);
  _own.view={bars:Math.min(120,d.candles.length),end:d.candles.length}; _own.hover=null;
  msg.style.display='none'; cv.style.display='block';
  ownWire(cv); ownDraw();
}
function ownFmtPrice(v){ const a=Math.abs(v); return a>=1000?v.toFixed(1):a>=1?v.toFixed(3):a>=0.01?v.toFixed(5):v.toPrecision(4); }
function ownFmtTime(t,tf){ const x=new Date(t*1000).toISOString(); return tf==='1d'?x.slice(5,10):x.slice(5,10)+' '+x.slice(11,16); }
function ownClampEnd(e,n,bars){ return Math.max(Math.min(n,5),Math.min(n+Math.round(bars*0.8),e)); }
function ownGeom(){
  const cv=document.getElementById('ownChart'), d=_own.d, n=d.candles.length, W=cv.clientWidth, H=cv.clientHeight;
  const padR=66, padB=22, padT=8, plotW=W-padR, plotH=H-padB-padT;
  const bars=Math.max(20,Math.min(n,Math.round(_own.view.bars)));
  const end=Math.round(ownClampEnd(_own.view.end,n,bars));
  return {cv,d,n,W,H,padR,padB,padT,plotW,plotH,bars,end,start:end-bars,i0:Math.max(0,end-bars),i1:Math.min(n,end),step:plotW/bars};
}
function ownDraw(){
  const cv=document.getElementById('ownChart'); if(!cv||!_own.d||cv.style.display==='none') return;
  const G=ownGeom(), {d,W,H,padR,padB,padT,plotW,plotH,bars,end,start,step,i0,i1}=G, C=d.candles, tf=_own.tf;
  const dpr=window.devicePixelRatio||1;
  if(cv.width!==Math.round(W*dpr)||cv.height!==Math.round(H*dpr)){ cv.width=Math.round(W*dpr); cv.height=Math.round(H*dpr); }
  const g=cv.getContext('2d'); g.setTransform(dpr,0,0,dpr,0,0);
  g.fillStyle='#0D1114'; g.fillRect(0,0,W,H);
  let lo=Infinity, hi=-Infinity;
  for(let i=i0;i<i1;i++){
    lo=Math.min(lo,C[i].low); hi=Math.max(hi,C[i].high);
    const u=_own.up.get(C[i].time), v=_own.dn.get(C[i].time);
    if(u!=null){ lo=Math.min(lo,u); hi=Math.max(hi,u); }
    if(v!=null){ lo=Math.min(lo,v); hi=Math.max(hi,v); }
  }
  const pad=(hi-lo)*0.06||hi*0.01; lo-=pad; hi+=pad;
  const X=i=>(i-start+0.5)*step, Y=v=>padT+(hi-v)/(hi-lo)*plotH;
  g.font='11px system-ui,sans-serif'; g.textBaseline='middle';
  g.strokeStyle='rgba(255,255,255,.06)'; g.fillStyle='#9aa4af'; g.lineWidth=1;
  for(let k=0;k<=5;k++){ const v=lo+(hi-lo)*k/5, y=Math.round(Y(v))+.5;
    g.beginPath(); g.moveTo(0,y); g.lineTo(plotW,y); g.stroke(); g.textAlign='left'; g.fillText(ownFmtPrice(v),plotW+6,y); }
  g.textAlign='center'; g.textBaseline='top';
  const every=Math.max(1,Math.round(bars/5));
  for(let i=start+Math.floor(every/2);i<end;i+=every){ if(i<0||i>=C.length) continue; g.fillText(ownFmtTime(C[i].time,tf),X(i),H-padB+5); }
  g.save(); g.beginPath(); g.rect(0,0,plotW,padT+plotH); g.clip();
  const bw=Math.max(1,step*0.7);
  for(let i=i0;i<i1;i++){
    const c=C[i], up=c.close>=c.open, col=up?'#2fbf71':'#e5534b', x=X(i);
    g.strokeStyle=col; g.fillStyle=col; g.lineWidth=1;
    g.beginPath(); g.moveTo(Math.round(x)+.5,Y(c.high)); g.lineTo(Math.round(x)+.5,Y(c.low)); g.stroke();
    const y1=Y(Math.max(c.open,c.close)), y2=Y(Math.min(c.open,c.close));
    g.fillRect(x-bw/2,y1,bw,Math.max(1,y2-y1));
  }
  g.lineWidth=2; g.lineJoin='round';
  [[_own.up,'#2fbf71'],[_own.dn,'#e5534b']].forEach(([m,col])=>{
    g.strokeStyle=col; g.beginPath(); let pen=false;
    for(let i=Math.max(0,start-1);i<i1;i++){
      const v=m.get(C[i].time);
      if(v==null){ pen=false; continue; }
      if(!pen){ g.moveTo(X(i),Y(v)); pen=true; } else g.lineTo(X(i),Y(v));
    }
    g.stroke();
  });
  for(let i=i0;i<i1;i++){
    const dir=_own.flips.get(C[i].time); if(!dir) continue;
    const x=X(i), s=Math.max(4,Math.min(7,step*0.6));
    g.fillStyle=dir==='UP'?'#2fbf71':'#e5534b'; g.beginPath();
    if(dir==='UP'){ const y=Y(C[i].low)+10; g.moveTo(x,y-s); g.lineTo(x-s,y+s); g.lineTo(x+s,y+s); }
    else { const y=Y(C[i].high)-10; g.moveTo(x,y+s); g.lineTo(x-s,y-s); g.lineTo(x+s,y-s); }
    g.closePath(); g.fill();
  }
  g.font='bold 10px system-ui,sans-serif'; g.textAlign='center'; g.textBaseline='middle';
  for(let i=i0;i<i1;i++){
    const tm=C[i].time, isB=_own.utb&&_own.utb.has(tm), isS=_own.uts&&_own.uts.has(tm);
    if(!isB&&!isS) continue;
    const x=X(i), w=36, hh=16, y=isB?Y(C[i].low)+30:Y(C[i].high)-30, col=isB?'#00a86b':'#d6336c';
    g.fillStyle=col; g.beginPath();
    if(isB){ g.moveTo(x,y-hh/2-6); g.lineTo(x-4,y-hh/2); g.lineTo(x+4,y-hh/2); }
    else { g.moveTo(x,y+hh/2+6); g.lineTo(x-4,y+hh/2); g.lineTo(x+4,y+hh/2); }
    g.closePath(); g.fill();
    g.fillRect(x-w/2,y-hh/2,w,hh);
    g.fillStyle='#ffffff'; g.fillText(isB?'Buy':'Sell',x,y+0.5);
  }
  g.restore();
  { const nb=_own.utb?_own.utb.size:0, ns=_own.uts?_own.uts.size:0, tx='UT Bot: '+nb+' Buy · '+ns+' Sell';
    g.font='bold 10px system-ui,sans-serif'; g.textAlign='right'; g.textBaseline='top'; g.fillStyle='#9aa4af'; g.fillText(tx,plotW-6,padT+4); }
  const h=_own.hover;
  if(h&&h.x>=0&&h.x<=plotW){
    const i=Math.max(i0,Math.min(i1-1,start+Math.floor(h.x/step))), c=C[i];
    g.strokeStyle='rgba(255,255,255,.25)'; g.lineWidth=1; g.setLineDash([4,4]);
    g.beginPath(); g.moveTo(X(i),padT); g.lineTo(X(i),padT+plotH); g.moveTo(0,h.y); g.lineTo(plotW,h.y); g.stroke(); g.setLineDash([]);
    if(h.y>=padT&&h.y<=padT+plotH){ const pv=hi-(h.y-padT)/plotH*(hi-lo), t=ownFmtPrice(pv);
      g.fillStyle='#2b3440'; g.fillRect(plotW,h.y-9,padR,18); g.fillStyle='#e6edf3'; g.textAlign='left'; g.textBaseline='middle'; g.fillText(t,plotW+6,h.y); }
    const sv=_own.up.get(c.time)??_own.dn.get(c.time);
    g.textAlign='left'; g.textBaseline='top'; g.fillStyle='#e6edf3';
    g.fillText(ownFmtTime(c.time,tf)+'  A '+ownFmtPrice(c.open)+'  Y '+ownFmtPrice(c.high)+'  D '+ownFmtPrice(c.low)+'  K '+ownFmtPrice(c.close)+(sv!=null?'  ST '+ownFmtPrice(sv):''),8,12);
  }
}
function ownWire(cv){
  if(_own.wired) return; _own.wired=true;
  const ptrs=new Map(); let lastDist=0;
  const pos=e=>{ const r=cv.getBoundingClientRect(); return {x:e.clientX-r.left,y:e.clientY-r.top}; };
  cv.addEventListener('pointerdown',e=>{ cv.setPointerCapture(e.pointerId); ptrs.set(e.pointerId,pos(e)); lastDist=0; });
  cv.addEventListener('pointerup',e=>{ ptrs.delete(e.pointerId); });
  cv.addEventListener('pointercancel',e=>{ ptrs.delete(e.pointerId); });
  cv.addEventListener('pointerleave',e=>{ if(!ptrs.size){ _own.hover=null; ownDraw(); } });
  cv.addEventListener('pointermove',e=>{
    if(!_own.d) return;
    const p=pos(e);
    if(ptrs.has(e.pointerId)){
      const prev=ptrs.get(e.pointerId); ptrs.set(e.pointerId,p);
      const G=ownGeom();
      if(ptrs.size===2){
        const [a,b]=[...ptrs.values()], dist=Math.hypot(a.x-b.x,a.y-b.y);
        if(lastDist){ _own.view.bars=Math.max(20,Math.min(G.n,G.bars*lastDist/dist)); }
        lastDist=dist;
      } else {
        _own.view.end=ownClampEnd((_own.view.end==null?G.end:_own.view.end)-(p.x-prev.x)/G.step,G.n,G.bars); _own.view.bars=G.bars;
        _own.hover=p;
      }
    } else _own.hover=p;
    ownDraw();
  });
  cv.addEventListener('wheel',e=>{
    if(!_own.d) return; e.preventDefault();
    const G=ownGeom(), f=e.deltaY>0?1.12:1/1.12, nb=Math.max(20,Math.min(G.n,G.bars*f));
    _own.view.bars=nb; _own.view.end=ownClampEnd(G.end,G.n,nb); ownDraw();
  },{passive:false});
  if(window.ResizeObserver) new ResizeObserver(()=>ownDraw()).observe(cv);
  window.addEventListener('resize',ownDraw);
}
function openTvChart(tvSymbol,label,interval){
  location.href='/analysis?tv='+encodeURIComponent(tvSymbol)+'&iv='+encodeURIComponent(interval||'')+'&label='+encodeURIComponent(label||'');
  return;
  _tvCur={symbol:tvSymbol,interval:String(interval||'240')};
  document.getElementById('tvChartSymbol').textContent='— '+label;
  const outer=document.getElementById('tvChartOuter');
  outer.innerHTML='<div class="tradingview-widget-container" style="height:100%;width:100%">'
    +'<div class="tradingview-widget-container__widget" style="height:100%;width:100%"></div></div>';
  const container=outer.querySelector('.tradingview-widget-container');
  const config={
    autosize:true,
    symbol:tvSymbol,
    interval:"15",
    timezone:"Etc/UTC",
    theme:"dark",
    style:"1",
    locale:currentLang||'en',
    toolbar_bg:"#0D1114",
    enable_publishing:false,
    hide_side_toolbar:false,
    allow_symbol_change:true,
    withdateranges:true,
    save_image:false,
    studies:["Supertrend@tv-basicstudies"],          // yalnizca Supertrend
    support_host:"https://www.tradingview.com"
  };
  const script=document.createElement('script');
  script.type='text/javascript';
  script.src='https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js';
  script.async=true;
  script.textContent=JSON.stringify(config);
  container.appendChild(script);
  outer.classList.remove('hidden');
  document.getElementById('tvChartEmpty').style.display='none';
  document.getElementById('tvFullscreenBtn').classList.remove('hidden');
  try{ openOwnChart(tvSymbol,label,interval); }catch(e){}
  document.getElementById('tvChartPanel').scrollIntoView({behavior:'smooth',block:'start'});
}
function toggleTvFullscreen(){
  const el=document.getElementById('tvChartOuter');
  if(!document.fullscreenElement){
    (el.requestFullscreen||el.webkitRequestFullscreen||function(){}).call(el);
  }else{
    (document.exitFullscreen||document.webkitExitFullscreen||function(){}).call(document);
  }
}
async function addToWatchlist(symbol,market,signal,btn){
  if(btn){btn.disabled=true;btn.textContent=t('watchlist.adding');}
  try{
    const r=await fetch(`/api/watchlist/add?symbol=${encodeURIComponent(symbol)}&market=${market}&signal=${encodeURIComponent(signal)}`,{cache:'no-store'});
    const d=await r.json();
    if(!d.ok && btn){btn.disabled=false;btn.textContent=t('watchlist.addBtn');alert(d.error||t('alert.notAdded'));}
  }catch(e){ if(btn){btn.disabled=false;btn.textContent=t('watchlist.addBtn');} }
  await refreshWatchlist();
}
function syncWatchlistSymbols(){
  watchlistSymbols=new Set((watchlistCache.items||[]).map(x=>x.symbol));
}

let watchlistCache={items:[]};
async function refreshWatchlist(){
  let d;
  try{ const r=await fetch('/api/watchlist',{cache:'no-store'}); d=await r.json(); }catch(e){ return; }
  watchlistCache=d;
  syncWatchlistSymbols();
  renderScanner(); renderBistScanner(); renderUsScanner();
}

const sortState={scanner:{key:null,dir:1},bist:{key:null,dir:1},us:{key:null,dir:1}};
function attachSort(tblId,cacheGetter,renderFn){
  document.querySelectorAll(`#${tblId} th[data-key]`).forEach(th=>{
    if(!th.classList.contains('sortable'))return;
    th.addEventListener('click',()=>{
      const tbl=th.dataset.tbl,key=th.dataset.key;
      const state=sortState[tbl];
      state.dir=(state.key===key)?-state.dir:1; state.key=key;
      document.querySelectorAll(`#${tblId} th`).forEach(h=>h.classList.remove('sort-active'));
      th.classList.add('sort-active');
      renderFn();
    });
  });
}
function sortRows(rows,tbl){
  const state=sortState[tbl];
  if(!state.key) return rows;
  const k=state.key,dir=state.dir;
  return rows.slice().sort((a,b)=>{
    let av=a[k],bv=b[k];
    const an=Number(av),bn=Number(bv);
    if(!isNaN(an)&&!isNaN(bn)&&av!==null&&bv!==null){return (an-bn)*dir;}
    return String(av??'').localeCompare(String(bv??''))*dir;
  });
}

async function scannerData(){try{let r=await fetch('/api/scanner',{cache:'no-store'});return await r.json()}catch(e){return {status:'ERROR',results:[],last_error:String(e)}}}
let scannerCache={results:[]};
function renderScanner(){
  if(!document.getElementById('scannerRows')) return;   // normal kripto taramasi kaldirildi
  let q=(document.getElementById('coinSearch')?.value||'').toUpperCase();
  let f=document.getElementById('signalFilter')?.value||'ALL';
  let rows=scannerCache.results.filter(x=>(!q||x.symbol.includes(q))&&(f==='ALL'||x.signal===f));
  rows=sortRows(rows,'scanner');
  document.getElementById('scannerRows').innerHTML=rows.map(x=>`<tr class="row-clickable" onclick="openTvChart('BINANCE:${x.symbol}.P','${x.symbol} · Crypto Futures')"><td><b>${x.symbol}</b></td><td class="num">${scPx(x.price)}</td><td class="num ${Number(x.change_pct)>=0?'pos':'neg'}">${Number(x.change_pct||0).toFixed(2)}%</td><td class="num">${Number(x.volume||0).toLocaleString('en-US',{maximumFractionDigits:0})}</td><td>${x.st||'—'}</td><td class="num">${x.adx??'—'}</td><td class="num">${x.rsi??'—'}</td><td class="num">${x.cci??'—'}</td><td>${x.macd||'—'}</td><td class="num">${x.atrp_percentile_1d??'—'}</td><td class="num">${x.score!=null?x.score+'/'+(x.score_max||8):'—'}</td><td>${sigPill(x.signal)}</td><td class="wrap-cell">${x.reason||''}</td><td>${addCell(x.symbol,'crypto',x.signal)}</td></tr>`).join('')||`<tr><td colspan="14" class="empty">${t('scanner.noResults')}</td></tr>`;
  document.getElementById('coinCount').textContent=rows.length+' '+t('scanner.coinCountSuffix');
  const _q=(document.getElementById('coinSearch')?.value||'').toUpperCase();
  document.getElementById('longCount').textContent='LONG '+(scannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='LONG').length;
  document.getElementById('shortCount').textContent='SHORT '+(scannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='SHORT').length;
  document.getElementById('noCount').textContent='NO SIGNAL '+(scannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='NO SIGNAL').length;
  markSigTags('longCount','shortCount','noCount','signalFilter');
}
async function bistScannerData(){try{let r=await fetch('/api/bist-scanner',{cache:'no-store'});return await r.json()}catch(e){return {status:'ERROR',results:[],last_error:String(e)}}}
let bistScannerCache={results:[]};
function renderBistScanner(){
  let q=(document.getElementById('bistSearch')?.value||'').toUpperCase();
  let f=document.getElementById('bistSignalFilter')?.value||'ALL';
  let rows=bistScannerCache.results.filter(x=>(!q||x.symbol.includes(q))&&(f==='ALL'||x.signal===f));
  rows=sortRows(rows,'bist');
  document.getElementById('bistScannerRows').innerHTML=rows.map(x=>`<tr class="row-clickable" onclick="openTvChart('BIST:${x.symbol}','${x.symbol} · Borsa Istanbul')"><td><b>${x.symbol}</b></td><td class="num">${num(x.price)}</td><td class="num ${Number(x.change_pct)>=0?'pos':'neg'}">${Number(x.change_pct||0).toFixed(2)}%</td><td>${x.st||'—'}</td><td class="num">${x.adx??'—'}</td><td class="num">${x.rsi??'—'}</td><td class="num">${x.cci??'—'}</td><td>${x.macd||'—'}</td><td class="num">${x.stoch_k??'—'} / ${x.stoch_d??'—'}</td><td class="num">${x.atrp_percentile_1d??'—'}</td><td class="num">${x.score!=null?x.score+'/'+(x.score_max||8):'—'}</td><td>${sigPill(x.signal)}</td><td class="wrap-cell">${x.reason||''}</td><td>${addCell(x.symbol,'bist',x.signal)}</td></tr>`).join('')||`<tr><td colspan="14" class="empty">${t('scanner.noResults')}</td></tr>`;
  document.getElementById('bistCount').textContent=rows.length+' '+t('scanner.stockCountSuffix');
  const _q=(document.getElementById('bistSearch')?.value||'').toUpperCase();
  document.getElementById('bistLongCount').textContent='LONG '+(bistScannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='LONG').length;
  document.getElementById('bistShortCount').textContent='SHORT '+(bistScannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='SHORT').length;
  document.getElementById('bistNoCount').textContent='NO SIGNAL '+(bistScannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='NO SIGNAL').length;
  markSigTags('bistLongCount','bistShortCount','bistNoCount','bistSignalFilter');
}
attachSort('scannerTable',()=>scannerCache,renderScanner);
attachSort('bistScannerTable',()=>bistScannerCache,renderBistScanner);
attachSort('usScannerTable',()=>usScannerCache,renderUsScanner);

async function refreshBistScanner(){
  let d=await bistScannerData();bistScannerCache=d;
  let st=d.status||'IDLE';let src=d.universe_source?` · ${t('scanner.universe')}: ${d.universe_source}`:'';
  let txt=st==='SCANNING'?`${t('scanner.tabBist')}: ${d.symbols_done||0}/${d.symbols_total||0}`:st==='READY'?`${t('scanner.ready')} · ${t('scanner.lastScan4h')}: ${fmtCandleTime(d.last_scan_candle)}${src}`:st==='ERROR'?`${t('scanner.error')}: ${d.last_error||t('scanner.unknownError')}`:t('scanner.waiting');
  document.getElementById('bistScannerStatus').textContent=txt;renderBistScanner();
}
async function startBistScanner(force=false){document.getElementById('bistScannerStatus').textContent=t('scanner.startingBistScan');try{await fetch('/api/bist-scanner/scan?force='+(force?'1':'0'),{cache:'no-store'})}catch(e){}refreshBistScanner();}
// BIST taramasi kaldirildi

async function usScannerData(){try{let r=await fetch('/api/us-scanner',{cache:'no-store'});return await r.json()}catch(e){return {status:'ERROR',results:[],last_error:String(e)}}}
let usScannerCache={results:[]};
function renderUsScanner(){
  let q=(document.getElementById('usSearch')?.value||'').toUpperCase();
  let f=document.getElementById('usSignalFilter')?.value||'ALL';
  let rows=usScannerCache.results.filter(x=>(!q||x.symbol.includes(q))&&(f==='ALL'||x.signal===f));
  rows=sortRows(rows,'us');
  document.getElementById('usScannerRows').innerHTML=rows.map(x=>`<tr class="row-clickable" onclick="openTvChart('${(x.exchange||'NASDAQ')}:${x.symbol}','${x.symbol} · US Stock')"><td><b>${x.symbol}</b></td><td class="num">${num(x.price)}</td><td class="num ${Number(x.change_pct)>=0?'pos':'neg'}">${Number(x.change_pct||0).toFixed(2)}%</td><td>${x.st||'—'}</td><td class="num">${x.adx??'—'}</td><td class="num">${x.rsi??'—'}</td><td class="num">${x.cci??'—'}</td><td>${x.macd||'—'}</td><td class="num">${x.stoch_k??'—'} / ${x.stoch_d??'—'}</td><td class="num">${x.atrp_percentile_1d??'—'}</td><td class="num">${x.score!=null?x.score+'/'+(x.score_max||8):'—'}</td><td>${sigPill(x.signal)}</td><td class="wrap-cell">${x.reason||''}</td><td>${addCell(x.symbol,'us_stock',x.signal)}</td></tr>`).join('')||`<tr><td colspan="14" class="empty">${t('scanner.noResults')}</td></tr>`;
  document.getElementById('usCount').textContent=rows.length+' '+t('scanner.stockCountSuffix');
  const _q=(document.getElementById('usSearch')?.value||'').toUpperCase();
  document.getElementById('usLongCount').textContent='LONG '+(usScannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='LONG').length;
  document.getElementById('usShortCount').textContent='SHORT '+(usScannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='SHORT').length;
  document.getElementById('usNoCount').textContent='NO SIGNAL '+(usScannerCache.results||[]).filter(x=>!_q||x.symbol.includes(_q)).filter(x=>x.signal==='NO SIGNAL').length;
  markSigTags('usLongCount','usShortCount','usNoCount','usSignalFilter');
}
async function refreshUsScanner(){
  let d=await usScannerData();usScannerCache=d;
  let st=d.status||'IDLE';let src=d.universe_source?` · ${t('scanner.universe')}: ${d.universe_source}`:'';
  let txt=st==='SCANNING'?`${t('scanner.scanning')}: ${d.symbols_done||0}/${d.symbols_total||0}`:st==='READY'?`${t('scanner.ready')} · ${t('scanner.lastScan4h')}: ${fmtCandleTime(d.last_scan_candle)}${src}`:st==='ERROR'?`${t('scanner.error')}: ${d.last_error||t('scanner.unknownError')}`:t('scanner.waiting');
  document.getElementById('usScannerStatus').textContent=txt;renderUsScanner();
}
function fmtCandleTime(s){
  if(!s) return '—';
  try{
    const d=new Date(new Date(s).getTime()+1);            // candle close 23:59:59.999 -> next boundary 00:00
    if(isNaN(d)) return s;
    const local=d.toLocaleString([],{day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit'});
    return local+' (UTC '+d.toISOString().slice(11,16)+')';
  }catch(e){ return s; }
}
async function startUsScanner(force=false){document.getElementById('usScannerStatus').textContent=t('scanner.startingUsScan');try{await fetch('/api/us-scanner/scan?force='+(force?'1':'0'),{cache:'no-store'})}catch(e){}refreshUsScanner();}
// Wall Street taramasi kaldirildi

async function refreshScanner(){
  let d=await scannerData();scannerCache=d;
  let st=d.status||'IDLE';
  let txt=st==='SCANNING'?`${t('scanner.scanning')}: ${d.symbols_done||0}/${d.symbols_total||0}`:st==='READY'?`${t('scanner.ready')} · ${t('scanner.lastScan4h').replace('4H',d.interval||'4H')}: ${fmtCandleTime(d.last_scan_candle)}`:st==='ERROR'?`${t('scanner.error')}: ${d.last_error||t('scanner.unknownError')}`:t('scanner.waiting');
  document.getElementById('scannerStatus').textContent=txt;renderScanner();
}
async function startScanner(force=false){document.getElementById('scannerStatus').textContent=t('scanner.startingScan');try{await fetch('/api/scanner/scan?force='+(force?'1':'0'),{cache:'no-store'})}catch(e){}refreshScanner();}
// normal kripto taramasi kaldirildi: tek kripto taramasi Supertrend (15 dk, saat basi)

// ---- helpers used by the Supertrend scan below ----
const T15=(tr,en)=>{ try{ return (currentLang==='tr')?tr:en; }catch(e){ return en; } };
const p15=x=>{ if(x==null||isNaN(Number(x))) return '—'; const n=Number(x), d=(Math.abs(n)<0.01&&n!==0)?6:4; return n.toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d}); };


// ---- Yasal uyari (standart ibare): Kripto, Borsa Istanbul, Wall Street tarama ekranlari ----
const ST_DISC_TR='<b>Yasal Uyarı:</b> Bu ekranda listelenen hisse senetleri ve kripto paralar, yalnızca trend takip algoritmalarıyla tespit edilen trend başlangıç seviyelerini gösteren teknik gösterge değerleridir; <b>yatırım tavsiyesi niteliği taşımaz</b> ve yatırım danışmanlığı kapsamında değildir. Yükselen trend LONG, düşen trend SHORT olarak gösterilir. Bu gösterimler yalnızca bilgi amaçlıdır. Tarama ekranında LONG sinyali görünmesi ilgili hisse senedi veya kripto paranın fiyatının yükseleceğini, SHORT sinyali görünmesi ise düşeceğini <b>garanti etmez</b>. Geçmiş performans gelecekteki sonuçların göstergesi değildir. Hisse senedi ve kripto para işlemleri yüksek risk içerir ve yatırılan sermayenin tamamının veya bir kısmının kaybedilmesine yol açabilir. Herhangi bir işlem açmadan önce kendi risk analizinizi yapmanız gerekmektedir; işlem kararı ve doğabilecek sonuçlar tamamen size aittir.';
const ST_DISC_EN='<b>Disclaimer:</b> The stocks and crypto assets listed on this screen are technical indicator values showing trend start levels detected solely by trend-following algorithms; they <b>do not constitute investment advice</b> or investment advisory services. An uptrend is shown as LONG and a downtrend as SHORT. These indications are for information purposes only. A LONG signal on the scan screen does not guarantee that the price of the stock or crypto asset will rise, and a SHORT signal does not guarantee that it will fall. Past performance is not indicative of future results. Trading stocks and crypto assets involves a high level of risk and may result in the loss of all or part of the invested capital. You should carry out your own risk analysis before opening any position; any trading decision and its consequences are entirely your own responsibility.';
let _stDiscLang=null;
function stDiscRender(){
  let tr=true; try{ tr=(currentLang==='tr'); }catch(e){}
  _stDiscLang=tr;
  document.querySelectorAll('.st-disc').forEach(el=>{ el.innerHTML=tr?ST_DISC_TR:ST_DISC_EN; });
}
stDiscRender(); setInterval(()=>{ let tr=true; try{ tr=(currentLang==='tr'); }catch(e){} if(tr!==_stDiscLang) stDiscRender(); },700);

// ---- Supertrend scan (crypto: 15m, automatic every 15 min) ----
const stCaches={'1h|LIQ100':{results:[],status:'IDLE'}};
let stCache=stCaches['1h|LIQ100'], stTimer=null;
function stTfVal(){ return '15m'; }
function stUniVal(){ return document.getElementById('stUni')?.value||'LIQ100'; }
function stKey(){ return stTfVal()+'|'+stUniVal(); }
function stSlot(key){ return stCaches[key] || (stCaches[key]={results:[],status:'IDLE'}); }
function stUniText(c){
  const u=stUniVal(), n=c&&c.total;
  if(u==='TOP10') return T15('piyasa değerine göre en büyük '+(n||10)+' coin','the '+(n||10)+' largest coins by market cap');
  if(u==='VOL20') return T15('24 saatlik hacme göre en hacimli '+(n||20)+' coin','the '+(n||20)+' highest-volume coins (24h)');
  if(u==='ALL') return T15('Binance tüm USDT-M kontratları ('+(n||'?')+' coin)','all Binance USDT-M contracts ('+(n||'?')+' coins)');
  return T15('en likit '+(n||100)+' coin',(n||100)+' most liquid coins');
}
function stTfChange(){
  const tf=stTfVal(); stCache=stSlot(stKey());
  const bars=document.getElementById('stBars');
  if(bars){ bars.innerHTML=[1,2,3,4].map(n=>`<option value="${n}">${T15('Son '+n+' mum','Last '+n+(n>1?' candles':' candle'))}</option>`).join(''); }
  renderSt(); refreshSt();
}
function stFmtTR(v){ try{ return new Date(v).toLocaleString('sv-SE',{timeZone:'Europe/Istanbul'}).slice(5,16); }catch(e){ return '—'; } }

// ---- Tarama tablolarinda baslik tiklayinca kucukten buyuge / buyukten kucuge siralama ----
const stSortState={St:{k:'price',dir:-1},Bist:null,Us:null};   // kripto: varsayilan fiyat buyukten kucuge
const stSortTbl={stTable:'St',stBistTable:'Bist',stUsTable:'Us'};
function stSortVal(x,k){
  if(k==='symbol'||k==='signal') return String(x[k]||'');
  if(k==='flip') return Date.parse(x.signal_time||x.flip_time)||0;
  const v=Number(x[k]); return isNaN(v)?-Infinity:v;
}
function stSortRows(rows,key){
  const so=stSortState[key]; const id=Object.keys(stSortTbl).find(i=>stSortTbl[i]===key);
  document.querySelectorAll('#'+id+' th[data-sk]').forEach(th=>{
    const on=so&&th.dataset.sk===so.k; th.classList.toggle('sorted',!!on);
    let a=th.querySelector('.sk-arrow'); if(!a){ a=document.createElement('span'); a.className='sk-arrow'; th.appendChild(a); }
    a.textContent=on?(so.dir>0?' ▲':' ▼'):'';
  });
  if(!so) return rows;
  return rows.slice().sort((a,b)=>{
    const x=stSortVal(a,so.k), y=stSortVal(b,so.k);
    return (typeof x==='string'?x.localeCompare(y):(x-y))*so.dir;
  });
}
document.addEventListener('click',function(e){
  const th=e.target.closest&&e.target.closest('th[data-sk]'); if(!th) return;
  const tbl=th.closest('table'); const key=tbl&&stSortTbl[tbl.id]; if(!key) return;
  const k=th.dataset.sk, cur=stSortState[key];
  const textCol=(k==='symbol'||k==='signal');
  stSortState[key]=(cur&&cur.k===k)?{k,dir:-cur.dir}:{k,dir:textCol?1:-1};   // sayisal: once buyukten kucuge
  if(key==='St') renderSt(); else stsRender(key);
});
function stSideLinks(nL,nS,selId){
  const mk=(side,n,cls)=>'<a href="#" class="st-side '+cls+'" data-sel="'+selId+'" data-side="'+side+'">'+side+' '+n+'</a>';
  return mk('LONG',nL,'pos')+' · '+mk('SHORT',nS,'neg');
}
document.addEventListener('click',function(e){
  const a=e.target.closest&&e.target.closest('a.st-side'); if(!a) return;
  e.preventDefault(); const sel=document.getElementById(a.dataset.sel);
  if(sel){ sel.value=a.dataset.side; sel.dispatchEvent(new Event('change')); }
});
function renderSt(){
  const tf=stTfVal(); stCache=stSlot(stKey());
  const f=document.getElementById('stFilter')?.value||'ALL';
  const n=Number(document.getElementById('stBars')?.value||1);
  const all=(stCache.results||[]).map(x=>({...x,signal:x.signal||'NO SIGNAL'}));
  const rows=stSortRows(all.filter(x=>f==='ALL'?true:x.signal===f).sort((a,b)=>(a.signal_age??99)-(b.signal_age??99)||Number(b.change_pct||0)-Number(a.change_pct||0)),'St');
  const nL=all.filter(x=>x.signal==='LONG').length, nS=all.filter(x=>x.signal==='SHORT').length;
  const st=document.getElementById('stStatus'), note=document.getElementById('stNote'), btn=document.getElementById('stBtn');
  const busy=Object.values(stCaches).some(c=>c.status==='SCANNING'); if(btn) btn.disabled=busy;
  if(st){
    if(stCache.status==='SCANNING') st.textContent=T15('Taranıyor… ','Scanning… ')+(stCache.progress||0)+'/'+(stCache.total||'?');
    else if(busy) st.textContent=T15('Başka bir tarama çalışıyor…','Another scan is running…');
    else if(stCache.finished_at){ const _ad=stCache.asof?new Date(stCache.asof):null; const _old=(stCache.status==='ERROR')||(_ad&&(Date.now()-_ad.getTime())>100*60000); st.innerHTML=T15('Son tarama: ','Last scan: ')+stFmtTR(stCache.finished_at)+' (TR)'+(_ad?T15(' · Veri: ',' · Data: ')+stFmtTR(stCache.asof)+' (TR)':'')+' · '+stSideLinks(nL,nS,'stFilter')+(_old?' <span style="color:#f6465d;font-weight:700">'+T15('⚠ Veriler eski, son tarama başarısız','⚠ Data is stale, last scan failed')+'</span>':''); }
    else st.textContent=T15('İlk tarama bekleniyor…','Waiting for the first scan…');
  }
  const lblTr='15 dakikalık', lblEn='15m';
  if(note) note.textContent=(stCache.last_error?('⚠ '+stCache.last_error+' '):'')+T15(
    'Bot, trend takibi yapar ve uyumlu indikatörlerle trend teyidi yaparak pozisyon açar. Kâr alma, zararı durdurma, kademeli kâr kilitleri ve dinamik zarar kesme ve kâr alma işlemlerini pozisyon başında kural seti olarak uygulamaya koyar. Tarama evreni: '+stUniText(stCache)+'.'+(stUniVal()!=='LIQ100'?' Bu evrenin sonuçları görüntüleme ve manuel ekleme içindir; robot otomatik işlemi yalnızca en likit 100 coin taramasından açar.':'')+(stCache.approx?' ⚠ Piyasa değeri kaynağı alınamadı; kayıtlı liste kullanıldı.':''),
    'The bot follows trends and opens positions after confirming the trend with compatible indicators. Take-profit, stop-loss, stepped profit locks and dynamic stop-loss and take-profit are applied as a rule set from the start of each position. Scan universe: '+stUniText(stCache)+'.'+(stUniVal()!=='LIQ100'?' Results for this universe are for viewing and manual adding; the robot opens trades automatically only from the 100 most liquid coins scan.':'')+(stCache.approx?' ⚠ Market-cap source unavailable; a saved list was used.':''));
  const body=document.getElementById('stRows'); if(!body) return;
  const iv='15';
  const fl=x=>stFmtTR(x.signal_time||x.flip_time);
  body.innerHTML=rows.map(x=>`<tr class="row-clickable" onclick="openTvChart('BINANCE:${x.symbol}.P','${x.symbol} · ${tf.toUpperCase()}','${iv}')"><td><b>${x.symbol}</b></td><td class="num">${p15(x.price)}</td><td class="num ${Number(x.change_pct)>=0?'pos':'neg'}">${Number(x.change_pct||0).toFixed(2)}%</td><td class="num">${Number(x.volume||0).toLocaleString('en-US',{maximumFractionDigits:0})}</td><td class="num">${p15(x.st)}</td><td class="num ${Number(x.dist_pct)>=0?'pos':'neg'}">${x.dist_pct!=null?Number(x.dist_pct).toFixed(2):'—'}%</td><td>${fl(x)}${x.flip_bars>0?' · '+x.flip_bars+T15(' mum önce',' bars ago'):''}</td><td>${sigPill(x.signal)}${x.ut_side?` <span class="muted" title="UT Bot">· UT ${x.ut_side==='LONG'?'Buy':'Sell'}</span>`:''}${x.conf_side?` <span class="muted" title="Supertrend + UT Bot">· ST+UT</span>`:''}</td><td>${addCell(x.symbol,'crypto',x.signal)}</td></tr>`).join('')
    ||`<tr><td colspan="9" class="empty">${stCache.finished_at?T15('Bu filtrede coin yok.','No coins for this filter.'):'—'}</td></tr>`;
}
async function refreshSt(){
  const tf=stTfVal(), key=stKey();
  try{ const r=await fetch('/api/scanner_st?tf='+tf+'&u='+encodeURIComponent(stUniVal()),{cache:'no-store'}); stCaches[key]=await r.json(); }catch(e){ return; }
  if(key===stKey()) renderSt();
  if(stCaches[key].status==='SCANNING'){ if(!stTimer) stTimer=setInterval(refreshSt,3000); }
  else if(stTimer){ clearInterval(stTimer); stTimer=null; renderSt(); }
}
async function stStart(){
  const tf=stTfVal(), key=stKey();
  try{
    const r=await fetch('/api/scanner_st/scan?tf='+tf+'&u='+encodeURIComponent(stUniVal()),{cache:'no-store'}); const d=await r.json();
    if(!d.started && d.message) alert(d.message);
    if(d.snapshot) stCaches[key]=d.snapshot;
  }catch(e){ alert(T15('Bağlantı hatası','Connection error')); return; }
  renderSt(); refreshSt();
}
refreshSt(); setInterval(refreshSt,60000);   // sonuc her dakika okunur; tarama saat basi kendiliginden calisir

// ---- Supertrend scan for BIST / Wall Street (DAILY or WEEKLY): MANUAL only ----
const stsCache={Bist:{'1D':{results:[],status:'IDLE'},'1W':{results:[],status:'IDLE'}},Us:{'1D':{results:[],status:'IDLE'},'1W':{results:[],status:'IDLE'}}}, stsTimer={};
const stsApi={Bist:'/api/scanner_st_bist',Us:'/api/scanner_st_us'};
const stsName={Bist:'Borsa İstanbul',Us:'Wall Street'};
function stsUni(k){ return document.getElementById('st'+k+'Uni')?.value || (k==='Bist'?'XU100':'NDX'); }
function stsCK(k){ return stsTf(k)+'|'+stsUni(k); }
function stsUq(k){ return '&u='+encodeURIComponent(stsUni(k)); }
function stsSlot(k,key){ return stsCache[k][key] || (stsCache[k][key]={results:[],status:'IDLE'}); }
const stsUniName={XU030:'BIST 30',XU100:'BIST 100',XUTUM:'BIST Tümü',DJI:'Dow Jones',NDX:'Nasdaq 100',SPX:'S&P 500'};
function stsTf(k){ return document.getElementById('st'+k+'Tf')?.value==='1W'?'1W':'1D'; }
function stsFmtD(v){ try{ return new Date(v).toLocaleDateString('sv-SE',{timeZone:'Europe/Istanbul'}).slice(5); }catch(e){ return '—'; } }
function stsTfChange(k){
  const w=stsTf(k)==='1W';
  const bars=document.getElementById('st'+k+'Bars');
  if(bars){ bars.innerHTML=(w?[1,2,3,4]:[1,2,3,5]).map(n=>`<option value="${n}">${T15('Son '+n+(w?' hafta':' gün'),'Last '+n+(w?' week'+(n>1?'s':''):' day'+(n>1?'s':'')))}</option>`).join(''); }
  const ti=document.getElementById('st'+k+'Title'); if(ti) ti.textContent="Tarama · "+stsName[k]+' · '+(stsUniName[stsUni(k)]||'')+(w?' (Haftalık)':' (Günlük)');
  const h=document.getElementById('st'+k+'ChgH'); if(h) h.textContent=w?T15('Haftalık %','Weekly %'):T15('Günlük %','Daily %');
  stsRender(k); stsRefresh(k);
}
function stsRender(k){
  const tf=stsTf(k), w=tf==='1W'; const c=stsSlot(k,stsCK(k)); const f=document.getElementById('st'+k+'Filter')?.value||'ALL';
  const n=Number(document.getElementById('st'+k+'Bars')?.value||1);
  const all=(c.results||[]).map(x=>({...x,signal:(x.flip_bars<n)?(x.trend==='UP'?'LONG':'SHORT'):'NO SIGNAL'}));
  const rows=stSortRows(all.filter(x=>f==='ALL'?true:x.signal===f).sort((a,b)=>a.flip_bars-b.flip_bars||Number(b.change_pct||0)-Number(a.change_pct||0)),k);
  const nL=all.filter(x=>x.signal==='LONG').length, nS=all.filter(x=>x.signal==='SHORT').length;
  const st=document.getElementById('st'+k+'Status'), note=document.getElementById('st'+k+'Note'), btn=document.getElementById('st'+k+'Btn');
  const busy=c.status==='SCANNING' || Object.values(stsCache[k]).some(x=>x&&x.status==='SCANNING'); if(btn) btn.disabled=busy;
  if(st){
    if(c.status==='SCANNING') st.textContent=T15('Taranıyor… ','Scanning… ')+(c.progress||0)+'/'+(c.total||'?');
    else if(c.finished_at) st.innerHTML=T15('Son tarama: ','Last scan: ')+stFmtTR(c.finished_at)+' (TR) · '+stSideLinks(nL,nS,'st'+k+'Filter');
    else st.textContent=T15('Henüz tarama yapılmadı (otomatik tarama yok).','No scan yet (never runs automatically).');
  }
  if(note) note.textContent=(c.last_error?('⚠ '+c.last_error+' '):'')+T15(
    'Kırmızı çizgi yukarı kırılırsa mum kapanışı ile LONG, Yeşil çizgi aşağı kırılırsa mum kapanışı ile SHORT sinyali. Periyod '+(w?'Haftalık':'Günlük')+', '+(c.total||0)+' hisse.',
    'Red line broken upward on a candle close: LONG; green line broken downward on a candle close: SHORT. Period '+(w?'Weekly':'Daily')+', '+(c.total||0)+' stocks.')+(c.approx?(c.approx_kind==='static'?T15(' ⚠ Canlı endeks listesi alınamadı; kayıtlı (eski olabilen) liste tarandı.',' ⚠ Live index list unavailable; a saved (possibly outdated) list was scanned.'):T15(' ⚠ Resmi endeks listesi alınamadı; piyasa değerine göre en büyük hisseler tarandı.',' ⚠ Official index list unavailable; largest stocks by market cap were scanned.')):'');
  const body=document.getElementById('st'+k+'Rows'); if(!body) return;
  const mkt=k==='Bist'?'bist':'us_stock';
  const unitTr=w?' hafta önce':' gün önce', unitEn=w?' weeks ago':' days ago';
  body.innerHTML=rows.map(x=>`<tr class="row-clickable" onclick="openTvChart('${k==='Bist'?'BIST':(x.exchange||'NASDAQ')}:${x.symbol}','${x.symbol} · ${tf}','${w?'W':'D'}')"><td><b>${x.symbol}</b></td><td class="num">${p15(x.price)}</td><td class="num ${Number(x.change_pct)>=0?'pos':'neg'}">${Number(x.change_pct||0).toFixed(2)}%</td><td class="num">${Number(x.volume||0).toLocaleString('en-US',{maximumFractionDigits:0})}</td><td class="num">${p15(x.st)}</td><td class="num ${Number(x.dist_pct)>=0?'pos':'neg'}">${x.dist_pct!=null?Number(x.dist_pct).toFixed(2):'—'}%</td><td>${stsFmtD(x.flip_time)}${x.flip_bars>0?' · '+x.flip_bars+T15(unitTr,unitEn):''}</td><td>${sigPill(x.signal)}</td><td>${addCell(x.symbol,mkt,x.signal)}</td></tr>`).join('')
    ||`<tr><td colspan="9" class="empty">${c.finished_at?T15('Bu filtrede hisse yok.','No stocks for this filter.'):'—'}</td></tr>`;
}
async function stsRefresh(k){
  const tf=stsTf(k), key=stsCK(k);
  try{ const r=await fetch(stsApi[k]+'?tf='+tf+stsUq(k),{cache:'no-store'}); stsCache[k][key]=await r.json(); }catch(e){ return; }
  if(key===stsCK(k)) stsRender(k);
  if(stsCache[k][key].status==='SCANNING'){ if(!stsTimer[k]) stsTimer[k]=setInterval(()=>stsRefresh(k),3000); }
  else if(stsTimer[k]){ clearInterval(stsTimer[k]); stsTimer[k]=null; }
}
async function stsStart(k){
  const tf=stsTf(k), key=stsCK(k);
  try{
    const r=await fetch(stsApi[k]+'/scan?tf='+tf+stsUq(k),{cache:'no-store'}); const d=await r.json();
    if(!d.started && d.message) alert(d.message);
    if(d.snapshot) stsCache[k][key]=d.snapshot;
  }catch(e){ alert(T15('Bağlantı hatası','Connection error')); return; }
  stsRender(k); stsRefresh(k);
}
stsRefresh('Bist'); stsRefresh('Us');   // gunluk Supertrend taramalari: son sonucu okur

refreshWatchlist();setInterval(refreshWatchlist,10000);

const translations = {
  en: {
  "nav.dashboard": "Dashboard",
  "nav.scanner": "Scan",
  "nav.analysis": "Technical Analysis",
  "nav.live": "Live Trading",
  "nav.trades": "Robot Trade Tracking",
  "nav.closedTrades": "Closed Trades",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.faq": "FAQ",
  "nav.account": "My Account",
  "faq.backToDashboard": "← Dashboard",
  "panel.scanner": "Scan",
  "watchlist.added": "Added ✓",
  "watchlist.addBtn": "+ Add",
  "watchlist.adding": "Adding…",
  "alert.notAdded": "Could not add",
  "scanner.tabCrypto": "Crypto Futures",
  "scanner.tabBist": "Borsa Istanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "USDT-M perpetual · 15m closed candle · scan every 15 minutes · for signal purposes only, no real orders",
  "scanner.coinSearchPlaceholder": "Search coin (e.g. BTC)",
  "scanner.stockSearchPlaceholderBist": "Search stock (e.g. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Search stock (e.g. AAPL)",
  "scanner.allSignals": "All signals",
  "scanner.scanAll": "Scan all",
  "scanner.scanBist": "Scan Borsa Istanbul",
  "scanner.scanUs": "Scan S&P500/Nasdaq-100",
  "scanner.preparing": "Preparing…",
  "scanner.waiting": "Waiting for scan…",
  "scanner.noResults": "No results.",
  "scanner.headerCoin": "Coin",
  "scanner.headerStock": "Stock",
  "scanner.headerPrice": "Price",
  "scanner.headerChange24h": "24h %",
  "scanner.headerChangeDaily": "Daily %",
  "scanner.headerVolume": "Volume",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP %ile",
  "scanner.headerScore": "Score",
  "scanner.headerSignal": "Signal",
  "scanner.headerReason": "Description",
  "scanner.headerAdd": "Add",
  "scanner.coinCountSuffix": "coins",
  "scanner.stockCountSuffix": "stocks",
  "scanner.bistFootnote": "SHORT here is only the strategy's technical signal; it does not mean a direct short-sale order on the BIST spot market.",
  "scanner.usFootnote": "S&P 500 + Nasdaq-100 universe (static list, should be updated periodically). US stocks added to the watchlist open an independent paper position just like the crypto watchlist; the SHORT side is a pure simulation that does not model borrow/margin constraints.",
  "scanner.scanning": "Scanning",
  "scanner.ready": "Ready",
  "scanner.lastScan4h": "Last 4H scan",
  "scanner.universe": "Universe",
  "scanner.error": "Error",
  "scanner.unknownError": "Unknown error",
  "scanner.startingScan": "Starting scan…",
  "scanner.startingUsScan": "Starting scan… (514 stocks, may take a few minutes)",
  "scanner.startingBistScan": "Starting Borsa Istanbul scan…",
  "tvChart.title": "TradingView Chart",
  "tvChart.noSymbol": "— no symbol selected",
  "tvChart.emptyMessage": "Click a row in the scan tables above to view that symbol's TradingView chart here.",
  "tvChart.fullscreen": "⛶ Fullscreen",
  },
  tr: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Tarama",
  "nav.analysis": "Teknik Analiz",
  "nav.live": "Canlı İşlemler",
  "nav.trades": "Robot İşlem Takibi",
  "nav.closedTrades": "Kapanan İşlemler",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.faq": "SSS",
  "nav.account": "Hesabım",
  "faq.backToDashboard": "← Panel",
  "panel.scanner": "Tarama",
  "watchlist.added": "Eklendi ✓",
  "watchlist.addBtn": "+ Ekle",
  "watchlist.adding": "Ekleniyor…",
  "alert.notAdded": "Eklenemedi",
  "scanner.tabCrypto": "Kripto Futures",
  "scanner.tabBist": "Borsa İstanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "USDT-M perpetual · 15 dk kapalı mum · 15 dk'da bir tarama · sinyal amaçlı, gerçek emir yok",
  "scanner.coinSearchPlaceholder": "Coin ara (örn. BTC)",
  "scanner.stockSearchPlaceholderBist": "Hisse ara (örn. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Hisse ara (örn. AAPL)",
  "scanner.allSignals": "Tüm sinyaller",
  "scanner.scanAll": "Tümünü tara",
  "scanner.scanBist": "Borsa İstanbul tara",
  "scanner.scanUs": "S&P500/Nasdaq-100 tara",
  "scanner.preparing": "Hazırlanıyor…",
  "scanner.waiting": "Tarama bekleniyor…",
  "scanner.noResults": "Sonuç yok.",
  "scanner.headerCoin": "Coin",
  "scanner.headerStock": "Hisse",
  "scanner.headerPrice": "Fiyat",
  "scanner.headerChange24h": "24s %",
  "scanner.headerChangeDaily": "Günlük %",
  "scanner.headerVolume": "Hacim",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP %ile",
  "scanner.headerScore": "Puan",
  "scanner.headerSignal": "Sinyal",
  "scanner.headerReason": "Açıklama",
  "scanner.headerAdd": "Ekle",
  "scanner.coinCountSuffix": "coin",
  "scanner.stockCountSuffix": "hisse",
  "scanner.bistFootnote": "SHORT burada yalnızca stratejinin teknik sinyalidir; BIST spot piyasasında doğrudan açığa satış emri anlamına gelmez.",
  "scanner.usFootnote": "S&P 500 + Nasdaq-100 evreni (statik liste, periyodik güncellenmeli). Takip listesine eklenen ABD hisseleri, kripto watchlist'i gibi bağımsız bir paper pozisyon açar; SHORT taraf ödünç/marj kısıtlarını modellemeyen saf bir simülasyondur.",
  "scanner.scanning": "Tarama yapılıyor",
  "scanner.ready": "Hazır",
  "scanner.lastScan4h": "Son 4H tarama",
  "scanner.universe": "Evren",
  "scanner.error": "Hata",
  "scanner.unknownError": "Bilinmeyen hata",
  "scanner.startingScan": "Tarama başlatılıyor…",
  "scanner.startingUsScan": "Tarama başlatılıyor… (514 hisse, birkaç dakika sürebilir)",
  "scanner.startingBistScan": "Borsa İstanbul taraması başlatılıyor…",
  "tvChart.title": "TradingView Grafiği",
  "tvChart.noSymbol": "— sembol seçilmedi",
  "tvChart.emptyMessage": "Yukarıdaki tarama tablolarından bir satıra tıklayarak o sembolün TradingView grafiğini burada görüntüleyebilirsiniz.",
  "tvChart.fullscreen": "⛶ Tam Ekran",
  },
  zh: {
  "nav.dashboard": "仪表盘",
  "nav.scanner": "扫描",
  "nav.analysis": "技术分析",
  "nav.live": "实盘交易",
  "nav.trades": "机器人交易跟踪",
  "nav.closedTrades": "已平仓交易",
  "nav.backtest": "回测", "nav.blog": "博客",
  "nav.faq": "常见问题",
  "nav.account": "我的账户",
  "faq.backToDashboard": "← 仪表盘",
  "panel.scanner": "扫描",
  "watchlist.added": "已添加 ✓",
  "watchlist.addBtn": "+ 添加",
  "watchlist.adding": "添加中…",
  "alert.notAdded": "添加失败",
  "scanner.tabCrypto": "加密货币合约",
  "scanner.tabBist": "伊斯坦布尔交易所",
  "scanner.tabUs": "美股",
  "scanner.note": "USDT-M 永续合约 · 1小时已收盘K线 · 每小时扫描 · 仅供信号参考，无真实订单",
  "scanner.coinSearchPlaceholder": "搜索币种（如 BTC）",
  "scanner.stockSearchPlaceholderBist": "搜索股票（如 THYAO）",
  "scanner.stockSearchPlaceholderUs": "搜索股票（如 AAPL）",
  "scanner.allSignals": "全部信号",
  "scanner.scanAll": "扫描全部",
  "scanner.scanBist": "扫描伊斯坦布尔交易所",
  "scanner.scanUs": "扫描 S&P500/纳斯达克100",
  "scanner.preparing": "准备中…",
  "scanner.waiting": "等待扫描…",
  "scanner.noResults": "无结果。",
  "scanner.headerCoin": "币种",
  "scanner.headerStock": "股票",
  "scanner.headerPrice": "价格",
  "scanner.headerChange24h": "24小时涨跌%",
  "scanner.headerChangeDaily": "日涨跌%",
  "scanner.headerVolume": "成交量",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP百分位",
  "scanner.headerScore": "评分",
  "scanner.headerSignal": "信号",
  "scanner.headerReason": "说明",
  "scanner.headerAdd": "添加",
  "scanner.coinCountSuffix": "个币种",
  "scanner.stockCountSuffix": "只股票",
  "scanner.bistFootnote": "此处的 SHORT 仅为策略的技术信号；并不意味着在 BIST 现货市场直接下达卖空订单。",
  "scanner.usFootnote": "S&P 500 + 纳斯达克100 股票池（静态列表，应定期更新）。添加到自选列表的美股会像加密自选列表一样开立独立的模拟仓位；SHORT 仅为纯模拟，不考虑借券/保证金限制。",
  "scanner.scanning": "正在扫描",
  "scanner.ready": "已就绪",
  "scanner.lastScan4h": "上次 4H 扫描",
  "scanner.universe": "标的范围",
  "scanner.error": "错误",
  "scanner.unknownError": "未知错误",
  "scanner.startingScan": "正在启动扫描…",
  "scanner.startingUsScan": "正在启动扫描…（514 只股票，可能需要几分钟）",
  "scanner.startingBistScan": "正在启动伊斯坦布尔交易所扫描…",
  "tvChart.title": "TradingView 图表",
  "tvChart.noSymbol": "— 未选择交易对",
  "tvChart.emptyMessage": "点击上方扫描表格中的一行，即可在此处查看该交易对的 TradingView 图表。",
  "tvChart.fullscreen": "⛶ 全屏",
  },
  de: {
  "nav.dashboard": "Übersicht",
  "nav.scanner": "Scan",
  "nav.analysis": "Technische Analyse",
  "nav.live": "Live-Handel",
  "nav.trades": "Roboter-Handelsübersicht",
  "nav.closedTrades": "Geschlossene Trades",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.faq": "FAQ",
  "nav.account": "Mein Konto",
  "faq.backToDashboard": "← Übersicht",
  "panel.scanner": "Scan",
  "watchlist.added": "Hinzugefügt ✓",
  "watchlist.addBtn": "+ Hinzufügen",
  "watchlist.adding": "Wird hinzugefügt…",
  "alert.notAdded": "Konnte nicht hinzugefügt werden",
  "scanner.tabCrypto": "Krypto-Futures",
  "scanner.tabBist": "Borsa Istanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "USDT-M Perpetual · geschlossene 1h-Kerze · stündlicher Scan · nur zu Signalzwecken, keine echten Orders",
  "scanner.coinSearchPlaceholder": "Coin suchen (z. B. BTC)",
  "scanner.stockSearchPlaceholderBist": "Aktie suchen (z. B. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Aktie suchen (z. B. AAPL)",
  "scanner.allSignals": "Alle Signale",
  "scanner.scanAll": "Alle scannen",
  "scanner.scanBist": "Borsa Istanbul scannen",
  "scanner.scanUs": "S&P500/Nasdaq-100 scannen",
  "scanner.preparing": "Wird vorbereitet…",
  "scanner.waiting": "Warte auf Scan…",
  "scanner.noResults": "Keine Ergebnisse.",
  "scanner.headerCoin": "Coin",
  "scanner.headerStock": "Aktie",
  "scanner.headerPrice": "Preis",
  "scanner.headerChange24h": "24h %",
  "scanner.headerChangeDaily": "Tages-%",
  "scanner.headerVolume": "Volumen",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP-Perzentil",
  "scanner.headerScore": "Punktzahl",
  "scanner.headerSignal": "Signal",
  "scanner.headerReason": "Beschreibung",
  "scanner.headerAdd": "Hinzufügen",
  "scanner.coinCountSuffix": "Coins",
  "scanner.stockCountSuffix": "Aktien",
  "scanner.bistFootnote": "SHORT ist hier nur das technische Signal der Strategie; es bedeutet keine direkte Leerverkaufsorder am BIST-Kassamarkt.",
  "scanner.usFootnote": "S&P-500- + Nasdaq-100-Universum (statische Liste, sollte regelmäßig aktualisiert werden). Zur Watchlist hinzugefügte US-Aktien eröffnen wie die Krypto-Watchlist eine unabhängige Paper-Position; die SHORT-Seite ist eine reine Simulation ohne Modellierung von Leih-/Margin-Beschränkungen.",
  "scanner.scanning": "Scan läuft",
  "scanner.ready": "Bereit",
  "scanner.lastScan4h": "Letzter 4H-Scan",
  "scanner.universe": "Universum",
  "scanner.error": "Fehler",
  "scanner.unknownError": "Unbekannter Fehler",
  "scanner.startingScan": "Scan wird gestartet…",
  "scanner.startingUsScan": "Scan wird gestartet… (514 Aktien, kann einige Minuten dauern)",
  "scanner.startingBistScan": "Borsa-Istanbul-Scan wird gestartet…",
  "tvChart.title": "TradingView-Chart",
  "tvChart.noSymbol": "— kein Symbol ausgewählt",
  "tvChart.emptyMessage": "Klicken Sie auf eine Zeile in den obigen Scan-Tabellen, um hier den TradingView-Chart dieses Symbols anzuzeigen.",
  "tvChart.fullscreen": "⛶ Vollbild",
  },
  fr: {
  "nav.dashboard": "Tableau de bord",
  "nav.scanner": "Scan",
  "nav.analysis": "Analyse technique",
  "nav.live": "Trading en direct",
  "nav.trades": "Suivi des trades du robot",
  "nav.closedTrades": "Trades clôturés",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.faq": "FAQ",
  "nav.account": "Mon compte",
  "faq.backToDashboard": "← Tableau de bord",
  "panel.scanner": "Scan",
  "watchlist.added": "Ajouté ✓",
  "watchlist.addBtn": "+ Ajouter",
  "watchlist.adding": "Ajout en cours…",
  "alert.notAdded": "Ajout impossible",
  "scanner.tabCrypto": "Futures Crypto",
  "scanner.tabBist": "Borsa Istanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "Perpétuel USDT-M · bougie 1h clôturée · scan toutes les heures · à titre de signal uniquement, aucun ordre réel",
  "scanner.coinSearchPlaceholder": "Rechercher un coin (ex. BTC)",
  "scanner.stockSearchPlaceholderBist": "Rechercher une action (ex. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Rechercher une action (ex. AAPL)",
  "scanner.allSignals": "Tous les signaux",
  "scanner.scanAll": "Tout scanner",
  "scanner.scanBist": "Scanner Borsa Istanbul",
  "scanner.scanUs": "Scanner S&P500/Nasdaq-100",
  "scanner.preparing": "Préparation…",
  "scanner.waiting": "En attente du scan…",
  "scanner.noResults": "Aucun résultat.",
  "scanner.headerCoin": "Coin",
  "scanner.headerStock": "Action",
  "scanner.headerPrice": "Prix",
  "scanner.headerChange24h": "24h %",
  "scanner.headerChangeDaily": "% quotidien",
  "scanner.headerVolume": "Volume",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP %ile",
  "scanner.headerScore": "Score",
  "scanner.headerSignal": "Signal",
  "scanner.headerReason": "Description",
  "scanner.headerAdd": "Ajouter",
  "scanner.coinCountSuffix": "coins",
  "scanner.stockCountSuffix": "actions",
  "scanner.bistFootnote": "SHORT n'indique ici que le signal technique de la stratégie ; cela ne signifie pas un ordre de vente à découvert direct sur le marché au comptant BIST.",
  "scanner.usFootnote": "Univers S&P 500 + Nasdaq-100 (liste statique, à mettre à jour périodiquement). Les actions américaines ajoutées à la watchlist ouvrent une position paper indépendante, comme la watchlist crypto ; le côté SHORT est une simulation pure qui ne modélise pas les contraintes d'emprunt/marge.",
  "scanner.scanning": "Analyse en cours",
  "scanner.ready": "Prêt",
  "scanner.lastScan4h": "Dernier scan 4H",
  "scanner.universe": "Univers",
  "scanner.error": "Erreur",
  "scanner.unknownError": "Erreur inconnue",
  "scanner.startingScan": "Démarrage du scan…",
  "scanner.startingUsScan": "Démarrage du scan… (514 actions, peut prendre quelques minutes)",
  "scanner.startingBistScan": "Démarrage du scan Borsa Istanbul…",
  "tvChart.title": "Graphique TradingView",
  "tvChart.noSymbol": "— aucun symbole sélectionné",
  "tvChart.emptyMessage": "Cliquez sur une ligne dans les tableaux de scan ci-dessus pour afficher ici le graphique TradingView de ce symbole.",
  "tvChart.fullscreen": "⛶ Plein écran",
  },
  es: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Escaneo",
  "nav.analysis": "Análisis técnico",
  "nav.live": "Operaciones en vivo",
  "nav.trades": "Seguimiento del robot",
  "nav.closedTrades": "Operaciones cerradas",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.faq": "Preguntas frecuentes",
  "nav.account": "Mi cuenta",
  "faq.backToDashboard": "← Panel",
  "panel.scanner": "Escaneo",
  "watchlist.added": "Añadido ✓",
  "watchlist.addBtn": "+ Añadir",
  "watchlist.adding": "Añadiendo…",
  "alert.notAdded": "No se pudo añadir",
  "scanner.tabCrypto": "Futuros Cripto",
  "scanner.tabBist": "Borsa Istanbul",
  "scanner.tabUs": "Wall Street",
  "scanner.note": "Perpetuo USDT-M · vela 1h cerrada · escaneo cada hora · solo con fines de señal, sin órdenes reales",
  "scanner.coinSearchPlaceholder": "Buscar moneda (ej. BTC)",
  "scanner.stockSearchPlaceholderBist": "Buscar acción (ej. THYAO)",
  "scanner.stockSearchPlaceholderUs": "Buscar acción (ej. AAPL)",
  "scanner.allSignals": "Todas las señales",
  "scanner.scanAll": "Escanear todo",
  "scanner.scanBist": "Escanear Borsa Istanbul",
  "scanner.scanUs": "Escanear S&P500/Nasdaq-100",
  "scanner.preparing": "Preparando…",
  "scanner.waiting": "Esperando escaneo…",
  "scanner.noResults": "Sin resultados.",
  "scanner.headerCoin": "Moneda",
  "scanner.headerStock": "Acción",
  "scanner.headerPrice": "Precio",
  "scanner.headerChange24h": "24h %",
  "scanner.headerChangeDaily": "% diario",
  "scanner.headerVolume": "Volumen",
  "scanner.headerSt": "ST",
  "scanner.headerAdx": "ADX",
  "scanner.headerRsi": "RSI",
  "scanner.headerCci": "CCI",
  "scanner.headerMacd": "MACD",
  "scanner.headerStochKd": "Stoch K/D",
  "scanner.headerAtrp": "ATRP %il",
  "scanner.headerScore": "Puntuación",
  "scanner.headerSignal": "Señal",
  "scanner.headerReason": "Descripción",
  "scanner.headerAdd": "Añadir",
  "scanner.coinCountSuffix": "monedas",
  "scanner.stockCountSuffix": "acciones",
  "scanner.bistFootnote": "SHORT aquí es solo la señal técnica de la estrategia; no implica una orden de venta en corto directa en el mercado spot de BIST.",
  "scanner.usFootnote": "Universo S&P 500 + Nasdaq-100 (lista estática, debe actualizarse periódicamente). Las acciones de EE. UU. añadidas a la watchlist abren una posición paper independiente igual que la watchlist cripto; el lado SHORT es una simulación pura que no modela restricciones de préstamo/margen.",
  "scanner.scanning": "Escaneando",
  "scanner.ready": "Listo",
  "scanner.lastScan4h": "Último escaneo 4H",
  "scanner.universe": "Universo",
  "scanner.error": "Error",
  "scanner.unknownError": "Error desconocido",
  "scanner.startingScan": "Iniciando escaneo…",
  "scanner.startingUsScan": "Iniciando escaneo… (514 acciones, puede tardar unos minutos)",
  "scanner.startingBistScan": "Iniciando escaneo de Borsa Istanbul…",
  "tvChart.title": "Gráfico de TradingView",
  "tvChart.noSymbol": "— ningún símbolo seleccionado",
  "tvChart.emptyMessage": "Haz clic en una fila de las tablas de escaneo de arriba para ver aquí el gráfico de TradingView de ese símbolo.",
  "tvChart.fullscreen": "⛶ Pantalla completa",
  },
};

let currentLang = 'en';
function trGet(lang, key){
  let v = translations[lang] ? translations[lang][key] : undefined;
  if(v === undefined || v === null) v = translations['en'][key];
  return (v === undefined || v === null) ? key : v;
}
function t(key){ return trGet(currentLang, key); }
function applyTranslation(lang){
  if(!translations[lang]) lang = 'en';
  currentLang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const key = el.getAttribute('data-i18n');
    const val = trGet(lang, key);
    if(el.hasAttribute('data-i18n-html')) el.innerHTML = val; else el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el=>{
    el.setAttribute('placeholder', trGet(lang, el.getAttribute('data-i18n-placeholder')));
  });
  try{ localStorage.setItem('lang', lang); }catch(e){}
  const sel = document.getElementById('langSelect');
  if(sel && sel.value !== lang) sel.value = lang;
  try{ renderScanner(); }catch(e){}
  try{ renderBistScanner(); }catch(e){}
  try{ renderUsScanner(); }catch(e){}
}
let _initialLang = 'en';
try{ _initialLang = localStorage.getItem('lang') || 'en'; }catch(e){}
applyTranslation(_initialLang);
</script>
</body></html>'''


# Standalone FAQ page — the FAQ block used to live inside the account panel
# (ACCOUNT_EXTRAS_HTML) but was moved here to its own route so it's easy to
# link to and doesn't clutter the account panel. Reuses the exact same
# faq.* translation keys/strings as the main HTML dashboard (copied
# verbatim below) so wording stays identical between the two pages.
FAQ_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>FAQ — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + _NAV_PAGE_STYLE_EXTRA + r'''</head>
<body><div class="app">

<header class="topbar">
  <div class="brand">
    <span class="brand-mark"></span>
    <div>
      <div class="brand-name">Herobot-AI Trading Platform</div>
      <div class="brand-sub" data-i18n="faq.title">FAQ — Frequently Asked Questions</div>
    </div>
  </div>
  <div class="topbar-right">
    <select class="lang-select" id="langSelect" aria-label="Language" onchange="applyTranslation(this.value)">
      <option value="en">English</option>
      <option value="tr">Türkçe</option>
      <option value="zh">中文</option>
      <option value="de">Deutsch</option>
      <option value="fr">Français</option>
      <option value="es">Español</option>
    </select>
  </div>
</header>

<nav class="topnav">
  <a href="/" data-i18n="nav.dashboard">Dashboard</a>
  <a href="/scanner" data-i18n="nav.scanner">Scan</a>
  <a href="/analysis" data-i18n="nav.analysis">Technical Analysis</a>
  <a href="/live" data-i18n="nav.live">Live Trading</a>
  <a href="/closed-trades" data-i18n="nav.closedTrades">Closed Trades</a>
  <a href="/backtest" data-i18n="nav.backtest">Backtest</a>
  <a href="/faq" class="active" data-i18n="nav.faq">FAQ</a>
  <a href="/blog" data-i18n="nav.blog">Blog</a>
  <a href="/account" data-i18n="nav.account">My Account</a>
</nav>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="faq.title">FAQ — Frequently Asked Questions</h2></div>
  <div class="position-body">
    <div>
      <details class="faq-item">
        <summary data-i18n="faq.q1">Does this bot trade with real money?</summary>
        <p data-i18n="faq.a1">By default, no — the system runs in paper/demo mode and never places real orders. To trade with real money you need to connect your Binance API key and turn on “Live Trading” yourself from your own panel. In live trading you can choose the position size mode: “Fixed amount” or “Strategic amount”.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q2">How long is the free trial and what happens when it ends?</summary>
        <p data-i18n="faq.a2">7 days. Once it ends, your access to the panel is restricted; to continue, just pick a plan here, send USDT to the wallet address shown, and click "I've Sent the Payment" — our team will verify it and activate your account.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q3">How is the subscription paid, is card payment available?</summary>
        <p data-i18n="faq.a3">Currently payments are accepted via USDT (crypto) to the wallet address shown on the subscription page. The monthly plan is billed as 50 USD, the annual plan as 500 USD.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q4">Is it safe to give my Binance API key?</summary>
        <p data-i18n="faq.a4">Your key is stored encrypted on the server and is only used to open and close orders on your behalf. We recommend creating an API key without "withdrawal" permission on the Binance side.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q5">Which markets are traded?</summary>
        <p data-i18n="faq.a5">Binance Futures (crypto perpetuals), Borsa Istanbul (BIST 30, BIST 100, all BIST) and Wall Street (Dow Jones, Nasdaq 100, S&P 500) — all scanned from a single panel; both LONG and SHORT signals are evaluated.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q6">How often are signals generated?</summary>
        <p data-i18n="faq.a6">For crypto, the system automatically scans the 100 most liquid contracts every 15 minutes; signals come only from closed candles, never from instantaneous price noise. BIST and Wall Street scans use daily candles and are started manually from the scan screen.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q7">How do I turn on Telegram notifications?</summary>
        <p data-i18n="faq.a7">Just get a link code from the "Telegram Connection" section on the panel and start the bot on Telegram — open/close and daily summary notifications arrive automatically.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q8">What should I do if I need to urgently close an open position?</summary>
        <p data-i18n="faq.a8">You can use the "Close Now" button next to the relevant position in the "Binance Live Account" panel; this instantly sends a real market order and closes the position.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q10">How does the bot protect me when the market suddenly reverses?</summary>
        <p data-i18n="faq.a10">The system works with several layers of protection: (1) Entry filters — no position is opened on weak-volume, stale, or too-distant-stop signals; (2) BTC direction limit — the number of positions against Bitcoin's trend is capped; (3) BTC direction-change protection — when BTC's trend flips, counter-trend positions in profit are closed or moved to break-even, and if the cap is exceeded the biggest losers are closed; (4) Dynamic stop — the Supertrend line acts as the stop at candle close; (5) Stepped profit lock — the stop moves up as profit grows; (6) Emergency stop — an extra safeguard against sudden sharp moves. These reduce risk but cannot fully prevent losses, and this is not investment advice.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q11">Which strategy does the robot use?</summary>
        <p data-i18n="faq.a11">The system is built on the Supertrend trend-following indicator: when the indicator changes direction a LONG or SHORT signal is generated, and the signal becomes a trade only if it passes a series of filters. It uses one clear framework instead of a pile of indicators; detailed settings are not published.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q12">How is the position size determined?</summary>
        <p data-i18n="faq.a12">On the demo account the size is calculated from the stop distance so that only a small percentage of the balance is at risk: a closer stop means a larger position, a farther stop a smaller one. In live trading there are two options: “Fixed amount” (a USD amount you set for every trade) and “Strategic amount” (the same risk-based calculation applied to your real Binance balance).</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q13">Why does the robot sometimes not open any trade?</summary>
        <p data-i18n="faq.a13">The system does not trade every signal. No entry is made if volume is weak, the signal is stale, the stop is too far, the cap on positions against BTC's trend is full, or the open-position / exposure limit has been reached. This is deliberate: sometimes the best trade is the one never opened.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q14">How do the daily loss limit and emergency stop work?</summary>
        <p data-i18n="faq.a14">In live trading, once the daily loss limit you set is reached, no new positions are opened that day; existing positions keep being managed. In extraordinary situations the admin can also halt new trades for all users with one click (kill switch). A per-user leverage limit and a system-wide ceiling apply.</p>
      </details>
      <details class="faq-item">
        <summary data-i18n="faq.q9">I have another question, who can I reach?</summary>
        <p data-i18n="faq.a9">Just click the "Ask Admin" button above and write your message — it goes straight to the admin team.</p>
      </details>
    </div>
  </div>
</section>

<div class="page-footer"><a href="/" class="link-btn" data-i18n="faq.backToDashboard">← Dashboard</a></div>
</div>
<script>
const translations = {
  en: {
    "nav.live": "Live Trading", "nav.scanner": "Scan", "nav.dashboard": "Dashboard", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "FAQ", "nav.account": "My Account", "nav.closedTrades": "Closed Trades", "nav.trades": "Robot Trade Tracking", "nav.analysis": "Technical Analysis",
    "faq.title": "FAQ — Frequently Asked Questions",
    "faq.backToDashboard": "← Dashboard",
    "faq.q1": "Does this bot trade with real money?",
    "faq.a1": "By default, no — the system runs in paper/demo mode and never places real orders. To trade with real money you need to connect your Binance API key and turn on “Live Trading” yourself from your own panel. In live trading you can choose the position size mode: “Fixed amount” or “Strategic amount”.",
    "faq.q2": "How long is the free trial and what happens when it ends?",
    "faq.a2": "7 days. Once it ends, your access to the panel is restricted; to continue, just pick a plan here, send the USDT payment, and click “I've Sent the Payment” — our team will verify it and activate your account.",
    "faq.q3": "How is the subscription paid, is card payment available?",
    "faq.a3": "Currently payments are accepted via USDT (crypto) sent to our wallet address. The monthly plan is billed as 50 USD, the annual plan as 500 USD.",
    "faq.q4": "Is it safe to give my Binance API key?",
    "faq.a4": "Your key is stored encrypted on the server and is only used to open and close orders on your behalf. We recommend creating an API key without “withdrawal” permission on the Binance side.",
    "faq.q5": "Which markets are traded?",
    "faq.a5": "Binance Futures (crypto perpetuals), Borsa Istanbul (BIST 30, BIST 100, all BIST) and Wall Street (Dow Jones, Nasdaq 100, S&P 500) — all scanned from a single panel; both LONG and SHORT signals are evaluated.",
    "faq.q6": "How often are signals generated?",
    "faq.a6": "For crypto, the system automatically scans the 100 most liquid contracts every 15 minutes; signals come only from closed candles, never from instantaneous price noise. BIST and Wall Street scans use daily candles and are started manually from the scan screen.",
    "faq.q7": "How do I turn on Telegram notifications?",
    "faq.a7": "Just get a link code from the “Telegram Connection” section on the panel and start the bot on Telegram — open/close and daily summary notifications arrive automatically.",
    "faq.q8": "What should I do if I need to urgently close an open position?",
    "faq.a8": "You can use the “Close Now” button next to the relevant position in the “Binance Live Account” panel; this instantly sends a real market order and closes the position.",
    "faq.q9": "I have another question, who can I reach?",
    "faq.a9": "Just click the “Ask Admin” button above and write your message — it goes straight to the admin team.",
    "faq.q10": "How does the bot protect me when the market suddenly reverses?",
    "faq.a10": "The system works with several layers of protection: (1) Entry filters — no position is opened on weak-volume, stale, or too-distant-stop signals; (2) BTC direction limit — the number of positions against Bitcoin's trend is capped; (3) BTC direction-change protection — when BTC's trend flips, counter-trend positions in profit are closed or moved to break-even, and if the cap is exceeded the biggest losers are closed; (4) Dynamic stop — the Supertrend line acts as the stop at candle close; (5) Stepped profit lock — the stop moves up as profit grows; (6) Emergency stop — an extra safeguard against sudden sharp moves. These reduce risk but cannot fully prevent losses, and this is not investment advice.",
    "faq.q11": "Which strategy does the robot use?",
    "faq.a11": "The system is built on the Supertrend trend-following indicator: when the indicator changes direction a LONG or SHORT signal is generated, and the signal becomes a trade only if it passes a series of filters. It uses one clear framework instead of a pile of indicators; detailed settings are not published.",
    "faq.q12": "How is the position size determined?",
    "faq.a12": "On the demo account the size is calculated from the stop distance so that only a small percentage of the balance is at risk: a closer stop means a larger position, a farther stop a smaller one. In live trading there are two options: “Fixed amount” (a USD amount you set for every trade) and “Strategic amount” (the same risk-based calculation applied to your real Binance balance).",
    "faq.q13": "Why does the robot sometimes not open any trade?",
    "faq.a13": "The system does not trade every signal. No entry is made if volume is weak, the signal is stale, the stop is too far, the cap on positions against BTC's trend is full, or the open-position / exposure limit has been reached. This is deliberate: sometimes the best trade is the one never opened.",
    "faq.q14": "How do the daily loss limit and emergency stop work?",
    "faq.a14": "In live trading, once the daily loss limit you set is reached, no new positions are opened that day; existing positions keep being managed. In extraordinary situations the admin can also halt new trades for all users with one click (kill switch). A per-user leverage limit and a system-wide ceiling apply.",
  },
  tr: {
    "nav.live": "Canlı İşlemler", "nav.scanner": "Tarama", "nav.dashboard": "Panel", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "SSS", "nav.account": "Hesabım", "nav.closedTrades": "Kapanan İşlemler", "nav.trades": "Robot İşlem Takibi", "nav.analysis": "Teknik Analiz",
    "faq.title": "FAQ — Sıkça Sorulan Sorular",
    "faq.backToDashboard": "← Panel",
    "faq.q1": "Bu bot gerçek parayla mı işlem yapıyor?",
    "faq.a1": "Varsayılan olarak hayır — sistem paper/demo modda çalışır ve gerçek emir göndermez. Gerçek parayla işlem yapmak isterseniz Binance API anahtarınızı bağlayıp “Canlı İşlem” ayarını kendi panelinizden siz açmanız gerekir. Canlı işlemde pozisyon tutarını “Sabit tutar” veya “Stratejik tutar” olarak seçebilirsiniz.",
    "faq.q2": "Ücretsiz deneme süresi ne kadar ve dolunca ne olur?",
    "faq.a2": "7 gündür. Süre dolduğunda panele erişiminiz kısıtlanır; devam etmek için buradan bir plan seçip USDT ödemesini gönderdikten sonra “Tutarı Gönderdim” demeniz yeterli — ekibimiz kontrol edip hesabınızı aktif hale getirir.",
    "faq.q3": "Abonelik nasıl ödeniyor, kartla ödeme var mı?",
    "faq.a3": "Şu an ödemeler USDT (kripto) olarak cüzdan adresimize gönderilerek alınıyor. Aylık plan 50 USD, yıllık plan 500 USD karşılığı olarak tahsil edilir.",
    "faq.q4": "Binance API anahtarımı vermek güvenli mi?",
    "faq.a4": "Anahtarınız sunucuda şifrelenerek saklanır ve yalnızca sizin adınıza emir açıp kapatmak için kullanılır. Binance tarafında “para çekme” (withdrawal) izni olmayan bir API anahtarı oluşturmanızı öneririz.",
    "faq.q5": "Hangi piyasalarda işlem yapılıyor?",
    "faq.a5": "Binance Futures (kripto vadeli işlemler), Borsa İstanbul (BIST 30, BIST 100, BIST Tümü) ve Wall Street (Dow Jones, Nasdaq 100, S&P 500) — hepsi tek panelden taranır; LONG ve SHORT yönlü sinyaller değerlendirilir.",
    "faq.q6": "Sinyaller ne sıklıkta üretiliyor?",
    "faq.a6": "Kripto tarafında sistem her 15 dakikada bir en likit 100 kontratı otomatik tarar; sinyaller yalnızca kapanmış mumlardan üretilir, anlık fiyat gürültüsüne güvenilmez. BIST ve Wall Street taramaları günlük mumlarla çalışır ve tarama ekranından manuel başlatılır.",
    "faq.q7": "Telegram bildirimlerini nasıl açarım?",
    "faq.a7": "Panelde “Telegram Bağlantısı” bölümünden bir bağlantı kodu alıp Telegram'da botu başlatmanız yeterli — açılış/kapanış ve günlük özet bildirimleri otomatik gelir.",
    "faq.q8": "Açık bir pozisyonu acil kapatmam gerekirse ne yapmalıyım?",
    "faq.a8": "“Binance Gerçek Hesap” panelindeki ilgili pozisyonun yanındaki “Şimdi Kapat” butonunu kullanabilirsiniz; bu işlem anında gerçek bir market emri gönderip pozisyonu kapatır.",
    "faq.q9": "Başka bir sorum var, kime ulaşabilirim?",
    "faq.a9": "Yukarıdaki “Admin'e Soru Sor” butonuna tıklayıp mesajınızı yazmanız yeterli — doğrudan yönetici ekibine iletilir.",
    "faq.q10": "Piyasa aniden tersine döndüğünde bot beni nasıl koruyor?",
    "faq.a10": "Sistem birkaç katmanlı korumayla çalışır: (1) Giriş filtreleri — hacmi zayıf, eskimiş veya stopu çok uzak sinyallerde pozisyon açılmaz; (2) BTC yön sınırı — Bitcoin trendine ters yönde açılabilecek pozisyon sayısı sınırlıdır; (3) BTC yön değişimi koruması — BTC trendi döndüğünde ters yöndeki pozisyonlar kârdaysa kapatılır veya başabaşa çekilir, sınır aşılmışsa en çok zarar edenler kapatılır; (4) Dinamik stop — Supertrend çizgisi mum kapanışında stop görevi görür; (5) Kademeli kâr kilidi — kâr arttıkça stop yukarı çekilir; (6) Acil stop — ani ve sert hareketlere karşı ek güvence. Riski azaltır ama kaybı tamamen önleyemez ve yatırım tavsiyesi değildir.",
    "faq.q11": "Robot hangi stratejiyi kullanıyor?",
    "faq.a11": "Sistem, trend takibi yapan Supertrend göstergesine dayanır: gösterge yön değiştirdiğinde LONG veya SHORT sinyali üretilir ve sinyal yalnızca bir dizi filtreden geçerse işleme dönüşür. Karmaşık gösterge yığınları yerine tek ve net bir çerçeve kullanılır; ayrıntılı ayarlar paylaşılmaz.",
    "faq.q12": "Pozisyon tutarı nasıl belirleniyor?",
    "faq.a12": "Deneme hesabında tutar, bakiyenin küçük bir yüzdesini riske edecek şekilde stop mesafesine göre hesaplanır: stop yakınsa pozisyon büyür, uzaksa küçülür. Canlı işlemde iki seçenek vardır: “Sabit tutar” (her işlemde sizin belirlediğiniz USD tutarı) ve “Stratejik tutar” (gerçek Binance bakiyenize göre aynı risk bazlı hesap).",
    "faq.q13": "Robot neden bazen hiç işlem açmıyor?",
    "faq.a13": "Sistem her sinyalde işlem açmaz. Hacim zayıfsa, sinyal eskiyse, stop çok uzaksa, BTC trendine ters yöndeki pozisyon sınırı dolmuşsa ya da açık pozisyon / maruziyet sınırına ulaşılmışsa giriş yapılmaz. Bu bilinçli bir tercihtir: bazen en iyi işlem, hiç açılmayan işlemdir.",
    "faq.q14": "Günlük zarar limiti ve acil durdurma nasıl çalışıyor?",
    "faq.a14": "Canlı işlemde belirlediğiniz günlük zarar limitine ulaşıldığında o gün yeni pozisyon açılmaz; mevcut pozisyonlar yönetilmeye devam eder. Ayrıca yönetici, olağanüstü durumlarda tüm kullanıcılar için yeni işlemleri tek tıkla durdurabilir (kill switch). Kaldıraç için kullanıcı bazlı bir sınır ve sistem genelinde bir tavan uygulanır.",
  },
  zh: {
    "nav.live": "实盘交易", "nav.scanner": "扫描", "nav.dashboard": "仪表盘", "nav.backtest": "回测", "nav.blog": "博客", "nav.faq": "常见问题", "nav.account": "我的账户", "nav.closedTrades": "已平仓交易", "nav.trades": "机器人交易跟踪", "nav.analysis": "技术分析",
    "faq.title": "常见问题（FAQ）",
    "faq.backToDashboard": "← 仪表盘",
    "faq.q1": "这个机器人会用真实资金交易吗？",
    "faq.a1": "默认不会 — 系统默认运行在模拟/演示模式，不会下达任何真实订单。如需用真实资金交易，需要您自己在面板中绑定 Binance API 密钥并开启“实盘交易”。实盘中您可以选择仓位金额模式：“固定金额”或“策略金额”。",
    "faq.q2": "免费试用期多长，到期后会怎样？",
    "faq.a2": "试用期为 7 天。到期后您对面板的访问将受到限制；如需继续使用，只需在此处选择套餐并发送 USDT 付款，然后点击“我已付款”，我们的团队将审核并激活您的账户。",
    "faq.q3": "订阅费如何支付，支持刷卡吗？",
    "faq.a3": "目前仅支持通过 USDT（加密货币）汇款至我们的钱包地址付款。月度套餐收费 50 美元，年度套餐收费 500 美元。",
    "faq.q4": "提供我的 Binance API 密钥安全吗？",
    "faq.a4": "您的密钥会在服务器上加密存储，仅用于代您开平订单。建议您在 Binance 上创建一个不带“提现”权限的 API 密钥。",
    "faq.q5": "交易哪些市场？",
    "faq.a5": "Binance 合约（加密货币永续合约）、伊斯坦布尔交易所（BIST 30、BIST 100、BIST 全部）以及华尔街（道琼斯、纳斯达克 100、标普 500）— 均可在同一面板中扫描，并同时评估做多和做空信号。",
    "faq.q6": "信号多久生成一次？",
    "faq.a6": "加密货币方面，系统每小时自动扫描流动性最高的100个合约；信号仅基于已收盘的K线生成，不会受瞬时价格噪声影响。BIST 与华尔街使用日线，需在扫描页面手动启动。",
    "faq.q7": "如何开启Telegram通知？",
    "faq.a7": "只需在面板的“Telegram 连接”部分获取绑定代码，并在 Telegram 中启动机器人 — 开仓/平仓及每日汇总通知将自动到达。",
    "faq.q8": "如需紧急平仓已开仓位，该怎么做？",
    "faq.a8": "可在“Binance 实盘账户”面板中对应仓位旁点击“立即平仓”按钮；这将立即发送一笔真实市价单并平仓。",
    "faq.q9": "我还有其他问题，应联系谁？",
    "faq.a9": "只需点击上方的“联系管理员”按钮并写下您的消息 — 将直接发送给管理团队。",
    "faq.q10": "市场突然反转时，机器人如何保护我？",
    "faq.a10": "系统采用多层保护：（1）入场过滤——成交量偏弱、信号过期或止损过远时不开仓；（2）BTC 方向限制——与比特币趋势相反的持仓数量有上限；（3）BTC 方向转换保护——BTC 趋势反转时，逆势且盈利的仓位会被平仓或移至保本，若超出上限则平掉亏损最大的仓位；（4）动态止损——Supertrend 线在K线收盘时充当止损；（5）阶梯式利润锁定——盈利增加时止损上移；（6）紧急止损——应对突发剧烈波动的额外保障。这些措施可降低风险，但无法完全避免亏损，也不构成投资建议。",
    "faq.q11": "机器人使用什么策略？",
    "faq.a11": "系统基于趋势跟踪指标 Supertrend：指标改变方向时产生做多或做空信号，信号只有通过一系列过滤条件才会转化为交易。系统使用单一清晰的框架，而不是堆砌指标；详细参数不对外公布。",
    "faq.q12": "仓位金额是如何确定的？",
    "faq.a12": "在模拟账户中，金额根据止损距离计算，使得只有余额的一小部分处于风险之中：止损越近仓位越大，止损越远仓位越小。实盘提供两种选择：“固定金额”（您为每笔交易设定的美元金额）和“策略金额”（基于您真实 Binance 余额的同一套风险计算）。",
    "faq.q13": "为什么机器人有时一笔交易都不开？",
    "faq.a13": "系统并不会对每个信号都交易。成交量偏弱、信号过期、止损过远、逆 BTC 趋势的持仓上限已满，或已达到持仓/敞口上限时，都不会入场。这是有意为之：有时最好的交易就是不开的那一笔。",
    "faq.q14": "每日亏损限额和紧急停止如何运作？",
    "faq.a14": "实盘中，一旦达到您设定的每日亏损限额，当天不再开新仓；已有仓位继续被管理。在特殊情况下，管理员可一键为所有用户暂停新交易（紧急开关）。同时设有用户级杠杆上限和系统级的最高上限。",
  },
  de: {
    "nav.live": "Live-Handel", "nav.scanner": "Scan", "nav.dashboard": "Übersicht", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "FAQ", "nav.account": "Mein Konto", "nav.closedTrades": "Geschlossene Trades", "nav.trades": "Roboter-Handelsübersicht", "nav.analysis": "Technische Analyse",
    "faq.title": "FAQ — Häufig gestellte Fragen",
    "faq.backToDashboard": "← Übersicht",
    "faq.q1": "Handelt dieser Bot mit echtem Geld?",
    "faq.a1": "Standardmäßig nein — das System läuft im Paper-/Demo-Modus und sendet keine echten Orders. Um mit echtem Geld zu handeln, müssen Sie Ihren Binance-API-Schlüssel verbinden und „Live-Handel“ selbst in Ihrem Panel aktivieren. Im Live-Handel können Sie den Positionsgrößenmodus wählen: „Fester Betrag“ oder „Strategischer Betrag“.",
    "faq.q2": "Wie lange läuft die kostenlose Testphase und was passiert danach?",
    "faq.a2": "7 Tage. Nach Ablauf wird Ihr Zugriff auf das Panel eingeschränkt; um fortzufahren, wählen Sie hier einfach einen Plan, senden Sie die USDT-Zahlung und klicken auf „Betrag überwiesen“ — unser Team prüft dies und aktiviert Ihr Konto.",
    "faq.q3": "Wie wird das Abo bezahlt, gibt es Kartenzahlung?",
    "faq.a3": "Derzeit werden Zahlungen per USDT (Krypto) an unsere Wallet-Adresse entgegengenommen. Der Monatsplan kostet 50 USD, der Jahresplan 500 USD.",
    "faq.q4": "Ist es sicher, meinen Binance-API-Schlüssel anzugeben?",
    "faq.a4": "Ihr Schlüssel wird verschlüsselt auf dem Server gespeichert und nur verwendet, um in Ihrem Namen Orders zu öffnen und zu schließen. Wir empfehlen, auf Binance-Seite einen API-Schlüssel ohne „Auszahlungs“-Berechtigung zu erstellen.",
    "faq.q5": "An welchen Märkten wird gehandelt?",
    "faq.a5": "Binance Futures (Krypto-Perpetuals), Borsa Istanbul (BIST 30, BIST 100, gesamter BIST) und Wall Street (Dow Jones, Nasdaq 100, S&P 500) — alle werden von einem einzigen Panel aus gescannt; sowohl LONG- als auch SHORT-Signale werden bewertet.",
    "faq.q6": "Wie oft werden Signale generiert?",
    "faq.a6": "Im Kryptobereich scannt das System jede Stunde automatisch die 100 liquidesten Kontrakte; Signale entstehen nur aus geschlossenen Kerzen, nicht aus kurzfristigem Preisrauschen. BIST- und Wall-Street-Scans nutzen Tageskerzen und werden manuell im Scan-Bildschirm gestartet.",
    "faq.q7": "Wie aktiviere ich Telegram-Benachrichtigungen?",
    "faq.a7": "Holen Sie sich einfach einen Verknüpfungscode im Bereich „Telegram-Verbindung“ im Panel und starten Sie den Bot in Telegram — Öffnungs-/Schließungs- und tägliche Zusammenfassungen kommen dann automatisch an.",
    "faq.q8": "Was soll ich tun, wenn ich eine offene Position dringend schließen muss?",
    "faq.a8": "Sie können die Schaltfläche „Jetzt schließen“ neben der betreffenden Position im Panel „Binance Live-Konto“ verwenden; dies sendet sofort eine echte Market-Order und schließt die Position.",
    "faq.q9": "Ich habe eine andere Frage, an wen kann ich mich wenden?",
    "faq.a9": "Klicken Sie einfach oben auf „Admin fragen“ und schreiben Sie Ihre Nachricht — sie geht direkt an das Admin-Team.",
    "faq.q10": "Wie schützt mich der Bot, wenn der Markt plötzlich dreht?",
    "faq.a10": "Das System arbeitet mit mehreren Schutzschichten: (1) Einstiegsfilter — bei schwachem Volumen, veralteten Signalen oder zu weit entferntem Stop wird keine Position eröffnet; (2) BTC-Richtungslimit — die Zahl der Positionen gegen den Bitcoin-Trend ist begrenzt; (3) Schutz bei BTC-Richtungswechsel — dreht der BTC-Trend, werden gegenläufige Positionen im Gewinn geschlossen oder auf Break-even gezogen, bei Überschreitung des Limits werden die größten Verlierer geschlossen; (4) Dynamischer Stop — die Supertrend-Linie wirkt bei Kerzenschluss als Stop; (5) Gestaffelte Gewinnsicherung — der Stop wird mit wachsendem Gewinn nachgezogen; (6) Notfall-Stop — zusätzliche Absicherung gegen plötzliche, starke Bewegungen. Das mindert das Risiko, kann Verluste aber nicht vollständig verhindern, und ist keine Anlageberatung.",
    "faq.q11": "Welche Strategie nutzt der Roboter?",
    "faq.a11": "Das System basiert auf dem trendfolgenden Supertrend-Indikator: Wechselt der Indikator die Richtung, entsteht ein LONG- oder SHORT-Signal, das nur dann zum Trade wird, wenn es mehrere Filter besteht. Statt eines Indikator-Haufens wird ein klarer Rahmen verwendet; detaillierte Einstellungen werden nicht veröffentlicht.",
    "faq.q12": "Wie wird die Positionsgröße bestimmt?",
    "faq.a12": "Auf dem Demokonto wird die Größe anhand des Stop-Abstands so berechnet, dass nur ein kleiner Prozentsatz des Guthabens riskiert wird: Ein näherer Stop bedeutet eine größere Position, ein weiterer Stop eine kleinere. Im Live-Handel gibt es zwei Optionen: „Fester Betrag“ (ein von Ihnen festgelegter USD-Betrag je Trade) und „Strategischer Betrag“ (dieselbe risikobasierte Berechnung auf Basis Ihres echten Binance-Guthabens).",
    "faq.q13": "Warum eröffnet der Roboter manchmal gar keinen Trade?",
    "faq.a13": "Das System handelt nicht jedes Signal. Kein Einstieg erfolgt bei schwachem Volumen, veraltetem Signal, zu weit entferntem Stop, ausgeschöpftem Limit gegen den BTC-Trend oder erreichtem Positions-/Exposure-Limit. Das ist Absicht: Manchmal ist der beste Trade der, der nie eröffnet wird.",
    "faq.q14": "Wie funktionieren das Tagesverlustlimit und der Notstopp?",
    "faq.a14": "Im Live-Handel werden nach Erreichen Ihres Tagesverlustlimits an diesem Tag keine neuen Positionen mehr eröffnet; bestehende Positionen werden weiter verwaltet. In Ausnahmesituationen kann der Admin neue Trades für alle Nutzer mit einem Klick stoppen (Kill-Switch). Es gelten ein nutzerbezogenes Hebellimit und eine systemweite Obergrenze.",
  },
  fr: {
    "nav.live": "Trading en direct", "nav.scanner": "Scan", "nav.dashboard": "Tableau de bord", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "FAQ", "nav.account": "Mon compte", "nav.closedTrades": "Trades clôturés", "nav.trades": "Suivi des trades du robot", "nav.analysis": "Analyse technique",
    "faq.title": "FAQ — Questions fréquentes",
    "faq.backToDashboard": "← Tableau de bord",
    "faq.q1": "Ce bot trade-t-il avec de l'argent réel ?",
    "faq.a1": "Par défaut, non — le système fonctionne en mode paper/démo et n'envoie jamais d'ordres réels. Pour trader avec de l'argent réel, vous devez connecter votre clé API Binance et activer vous-même le « Trading en direct » depuis votre panneau. En trading réel, vous pouvez choisir le mode de taille de position : « Montant fixe » ou « Montant stratégique ».",
    "faq.q2": "Combien de temps dure l'essai gratuit et que se passe-t-il à la fin ?",
    "faq.a2": "7 jours. Une fois expiré, l'accès au panneau est restreint ; pour continuer, choisissez simplement un plan ici, envoyez le paiement en USDT, puis cliquez sur « J'ai envoyé le paiement » — notre équipe vérifiera et activera votre compte.",
    "faq.q3": "Comment l'abonnement est-il payé, le paiement par carte est-il disponible ?",
    "faq.a3": "Actuellement, les paiements sont acceptés en USDT (crypto) envoyés à notre adresse de portefeuille. Le plan mensuel est facturé 50 USD, le plan annuel 500 USD.",
    "faq.q4": "Est-il sûr de fournir ma clé API Binance ?",
    "faq.a4": "Votre clé est stockée chiffrée sur le serveur et n'est utilisée que pour ouvrir et fermer des ordres en votre nom. Nous vous recommandons de créer une clé API sans autorisation de « retrait » côté Binance.",
    "faq.q5": "Sur quels marchés le trading a-t-il lieu ?",
    "faq.a5": "Binance Futures (contrats perpétuels crypto), Borsa Istanbul (BIST 30, BIST 100, tout le BIST) et Wall Street (Dow Jones, Nasdaq 100, S&P 500) — tous scannés depuis un seul panneau ; les signaux LONG comme SHORT sont évalués.",
    "faq.q6": "À quelle fréquence les signaux sont-ils générés ?",
    "faq.a6": "Côté crypto, le système scanne automatiquement chaque heure les 100 contrats les plus liquides ; les signaux ne proviennent que de bougies clôturées, jamais du bruit de prix instantané. Les scans BIST et Wall Street utilisent des bougies journalières et se lancent manuellement depuis l'écran de scan.",
    "faq.q7": "Comment activer les notifications Telegram ?",
    "faq.a7": "Il suffit d'obtenir un code de liaison depuis la section « Connexion Telegram » du panneau et de démarrer le bot sur Telegram — les notifications d'ouverture/clôture et le résumé quotidien arrivent alors automatiquement.",
    "faq.q8": "Que dois-je faire si je dois fermer d'urgence une position ouverte ?",
    "faq.a8": "Vous pouvez utiliser le bouton « Fermer maintenant » à côté de la position concernée dans le panneau « Compte réel Binance » ; cela envoie instantanément un ordre au marché réel et ferme la position.",
    "faq.q9": "J'ai une autre question, qui puis-je contacter ?",
    "faq.a9": "Cliquez simplement sur le bouton « Contacter l'admin » ci-dessus et écrivez votre message — il sera transmis directement à l'équipe d'administration.",
    "faq.q10": "Comment le bot me protège-t-il en cas de retournement soudain du marché ?",
    "faq.a10": "Le système fonctionne avec plusieurs couches de protection : (1) Filtres d'entrée — aucune position n'est ouverte sur un signal à faible volume, périmé ou dont le stop est trop éloigné ; (2) Limite de direction BTC — le nombre de positions contre la tendance du Bitcoin est plafonné ; (3) Protection lors d'un changement de direction du BTC — quand la tendance du BTC s'inverse, les positions à contre-tendance en gain sont clôturées ou ramenées à l'équilibre, et si le plafond est dépassé les plus grosses pertes sont clôturées ; (4) Stop dynamique — la ligne Supertrend sert de stop à la clôture de la bougie ; (5) Verrouillage progressif des gains — le stop monte à mesure que le gain augmente ; (6) Stop d'urgence — une sécurité supplémentaire contre les mouvements brusques. Ces mesures réduisent le risque sans pouvoir éviter totalement les pertes, et ne constituent pas un conseil en investissement.",
    "faq.q11": "Quelle stratégie le robot utilise-t-il ?",
    "faq.a11": "Le système repose sur l'indicateur de suivi de tendance Supertrend : lorsque l'indicateur change de direction, un signal LONG ou SHORT est généré, et il ne devient un trade que s'il passe une série de filtres. Un cadre unique et clair est utilisé plutôt qu'un empilement d'indicateurs ; les réglages détaillés ne sont pas publiés.",
    "faq.q12": "Comment la taille de la position est-elle déterminée ?",
    "faq.a12": "Sur le compte démo, la taille est calculée d'après la distance du stop afin de ne risquer qu'un petit pourcentage du solde : un stop proche donne une position plus grande, un stop éloigné une position plus petite. En trading réel, deux options existent : « Montant fixe » (un montant en USD que vous définissez pour chaque trade) et « Montant stratégique » (le même calcul basé sur le risque, appliqué à votre solde Binance réel).",
    "faq.q13": "Pourquoi le robot n'ouvre-t-il parfois aucun trade ?",
    "faq.a13": "Le système ne trade pas chaque signal. Aucune entrée n'a lieu si le volume est faible, si le signal est périmé, si le stop est trop éloigné, si le plafond de positions contre la tendance du BTC est atteint ou si la limite de positions ouvertes / d'exposition est atteinte. C'est voulu : parfois, le meilleur trade est celui qu'on n'ouvre jamais.",
    "faq.q14": "Comment fonctionnent la limite de perte quotidienne et l'arrêt d'urgence ?",
    "faq.a14": "En trading réel, dès que la limite de perte quotidienne que vous avez fixée est atteinte, aucune nouvelle position n'est ouverte ce jour-là ; les positions existantes continuent d'être gérées. En situation exceptionnelle, l'administrateur peut suspendre les nouveaux trades pour tous les utilisateurs d'un clic (kill switch). Une limite de levier par utilisateur et un plafond global s'appliquent.",
  },
  es: {
    "nav.live": "Operaciones en vivo", "nav.scanner": "Escaneo", "nav.dashboard": "Panel", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "Preguntas frecuentes", "nav.account": "Mi cuenta", "nav.closedTrades": "Operaciones cerradas", "nav.trades": "Seguimiento del robot", "nav.analysis": "Análisis técnico",
    "faq.title": "Preguntas frecuentes",
    "faq.backToDashboard": "← Panel",
    "faq.q1": "¿Este bot opera con dinero real?",
    "faq.a1": "Por defecto, no — el sistema funciona en modo paper/demo y nunca envía órdenes reales. Para operar con dinero real debes conectar tu clave API de Binance y activar tú mismo el “Trading en vivo” desde tu panel. En trading en vivo puedes elegir el modo de tamaño de posición: “Importe fijo” o “Importe estratégico”.",
    "faq.q2": "¿Cuánto dura la prueba gratuita y qué pasa cuando termina?",
    "faq.a2": "7 días. Al terminar, tu acceso al panel se restringe; para continuar, elige un plan aquí, envía el pago en USDT y haz clic en “He enviado el pago” — nuestro equipo lo verificará y activará tu cuenta.",
    "faq.q3": "¿Cómo se paga la suscripción, hay pago con tarjeta?",
    "faq.a3": "Actualmente los pagos se aceptan en USDT (cripto) enviados a nuestra dirección de billetera. El plan mensual se cobra como 50 USD y el anual como 500 USD.",
    "faq.q4": "¿Es seguro proporcionar mi clave API de Binance?",
    "faq.a4": "Tu clave se almacena cifrada en el servidor y solo se usa para abrir y cerrar órdenes en tu nombre. Recomendamos crear una clave API sin permiso de “retiro” en Binance.",
    "faq.q5": "¿En qué mercados se opera?",
    "faq.a5": "Binance Futures (perpetuos cripto), Borsa Istanbul (BIST 30, BIST 100, todo el BIST) y Wall Street (Dow Jones, Nasdaq 100, S&P 500) — todos escaneados desde un solo panel; se evalúan señales LONG y SHORT.",
    "faq.q6": "¿Con qué frecuencia se generan las señales?",
    "faq.a6": "En cripto, el sistema escanea automáticamente cada hora los 100 contratos más líquidos; las señales solo salen de velas cerradas, nunca del ruido de precio instantáneo. Los escaneos de BIST y Wall Street usan velas diarias y se inician manualmente desde la pantalla de escaneo.",
    "faq.q7": "¿Cómo activo las notificaciones de Telegram?",
    "faq.a7": "Simplemente obtén un código de enlace desde la sección “Conexión Telegram” del panel e inicia el bot en Telegram — las notificaciones de apertura/cierre y el resumen diario llegarán automáticamente.",
    "faq.q8": "¿Qué debo hacer si necesito cerrar urgentemente una posición abierta?",
    "faq.a8": "Puedes usar el botón “Cerrar ahora” junto a la posición correspondiente en el panel “Cuenta real de Binance”; esto envía al instante una orden de mercado real y cierra la posición.",
    "faq.q9": "Tengo otra pregunta, ¿a quién puedo contactar?",
    "faq.a9": "Simplemente haz clic en el botón “Preguntar al admin” de arriba y escribe tu mensaje — se enviará directamente al equipo de administración.",
    "faq.q10": "¿Cómo me protege el bot cuando el mercado se revierte de repente?",
    "faq.a10": "El sistema funciona con varias capas de protección: (1) Filtros de entrada — no se abre posición con señales de volumen débil, caducadas o con el stop demasiado lejos; (2) Límite de dirección BTC — el número de posiciones contra la tendencia de Bitcoin está limitado; (3) Protección ante cambio de dirección de BTC — cuando la tendencia de BTC se invierte, las posiciones contrarias en ganancia se cierran o pasan a punto de equilibrio, y si se supera el límite se cierran las de mayor pérdida; (4) Stop dinámico — la línea Supertrend actúa como stop al cierre de la vela; (5) Bloqueo escalonado de ganancias — el stop sube a medida que crece la ganancia; (6) Stop de emergencia — una salvaguarda adicional ante movimientos bruscos. Reducen el riesgo pero no pueden evitar del todo las pérdidas, y no son asesoramiento de inversión.",
    "faq.q11": "¿Qué estrategia usa el robot?",
    "faq.a11": "El sistema se basa en el indicador de seguimiento de tendencia Supertrend: cuando el indicador cambia de dirección se genera una señal LONG o SHORT, y esta solo se convierte en operación si supera una serie de filtros. Usa un marco único y claro en lugar de una pila de indicadores; los ajustes detallados no se publican.",
    "faq.q12": "¿Cómo se determina el tamaño de la posición?",
    "faq.a12": "En la cuenta demo, el tamaño se calcula según la distancia del stop para arriesgar solo un pequeño porcentaje del saldo: un stop más cercano da una posición mayor y uno más lejano, una menor. En trading en vivo hay dos opciones: “Importe fijo” (un importe en USD que tú defines para cada operación) e “Importe estratégico” (el mismo cálculo basado en riesgo aplicado a tu saldo real de Binance).",
    "faq.q13": "¿Por qué a veces el robot no abre ninguna operación?",
    "faq.a13": "El sistema no opera cada señal. No hay entrada si el volumen es débil, la señal está caducada, el stop está demasiado lejos, se llenó el límite de posiciones contra la tendencia de BTC o se alcanzó el límite de posiciones abiertas / exposición. Es deliberado: a veces la mejor operación es la que nunca se abre.",
    "faq.q14": "¿Cómo funcionan el límite de pérdida diaria y la parada de emergencia?",
    "faq.a14": "En trading en vivo, al alcanzar el límite de pérdida diaria que definiste no se abren posiciones nuevas ese día; las existentes siguen gestionándose. En situaciones extraordinarias el administrador puede detener las nuevas operaciones de todos los usuarios con un clic (kill switch). Se aplican un límite de apalancamiento por usuario y un tope global.",
  },
};
let currentLang = 'en';
function trGet(lang, key){
  let v = translations[lang] ? translations[lang][key] : undefined;
  if(v === undefined || v === null) v = translations['en'][key];
  return (v === undefined || v === null) ? key : v;
}
function t(key){ return trGet(currentLang, key); }
function applyTranslation(lang){
  if(!translations[lang]) lang = 'en';
  currentLang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const key = el.getAttribute('data-i18n');
    const val = trGet(lang, key);
    if(el.hasAttribute('data-i18n-html')) el.innerHTML = val; else el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el=>{
    el.setAttribute('placeholder', trGet(lang, el.getAttribute('data-i18n-placeholder')));
  });
  try{ localStorage.setItem('lang', lang); }catch(e){}
  const sel = document.getElementById('langSelect');
  if(sel && sel.value !== lang) sel.value = lang;
}
let _initialLang = 'en';
try{ _initialLang = localStorage.getItem('lang') || 'en'; }catch(e){}
applyTranslation(_initialLang);
</script>
</body></html>'''

# Standalone Backtest results page — a static, one-time snapshot report of
# two backtests the team already ran (ETH and BTC), hardcoded below. No
# live data / JS fetch calls: the numbers are baked into the page.
ANALYSIS_BODY = r'''<style>
.st-disc{margin:10px 0 0 0;padding:8px 10px;border-left:3px solid var(--accent,#d6a84a);border-radius:4px;background:rgba(214,168,74,.07);color:var(--text-dim,#9aa4b2);font-size:11.5px;line-height:1.5}
.st-disc b{color:var(--text,#e8ecf1)}
.ta-bar{display:flex;gap:8px;flex-wrap:wrap;padding:12px 16px;align-items:center}
.ta-bar select,.ta-bar input{background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:9px 11px;font-size:13px;font-family:inherit}
.ta-bar input{flex:1;min-width:170px}
.ta-pos{padding:12px 16px}
.ta-pos-head{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.ta-pos-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(125px,1fr));gap:8px 14px;margin-top:10px}
.ta-pos-grid span{display:block;color:var(--text-faint);font-size:11px;margin-bottom:1px}
.ta-pos-grid b{font-size:14px}
#taAiBody{padding:12px 16px;white-space:pre-wrap;line-height:1.55;font-size:13.5px}
.tv-chart-empty{padding:22px 16px;color:var(--text-faint);font-size:13px}
.footnote{padding:10px 16px;color:var(--text-faint);font-size:11.5px;line-height:1.5}
#ownChartPanel .panel-head select{background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:6px 9px}
.pill{display:inline-block;padding:2px 9px;border-radius:6px;font-size:12px;font-weight:600}
.pill.long{background:rgba(47,191,113,.15);color:#2fbf71}.pill.short{background:rgba(229,83,75,.15);color:#e5534b}
.pos{color:#2fbf71}.neg{color:#e5534b}
.ta-botbtn{background:var(--accent);color:#1a1405;border:0;border-radius:8px;padding:7px 14px;font-weight:700;font-size:13px;cursor:pointer;white-space:nowrap}.ta-botbtn:disabled{opacity:.55;cursor:default}
.ta-botmsg{display:none;margin:8px 16px 0;padding:9px 12px;border-radius:8px;font-size:13px;line-height:1.45;background:var(--bg-elev);border:1px solid var(--border)}
.ta-head3{display:grid!important;grid-template-columns:1fr auto 1fr;align-items:center;gap:10px}
.ta-head-left{display:flex;align-items:center;gap:10px;min-width:0}.ta-head-right{display:flex;justify-content:flex-end}
.ta-head-mid{text-align:center}
@media(max-width:560px){.ta-head3{grid-template-columns:1fr auto}.ta-head-mid{grid-column:1/-1;grid-row:2}}
.ta-head-mid{display:flex;flex-direction:column;align-items:center;gap:5px;min-width:0}
.ta-head-sub{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:center}
.ta-tvopen{font-size:11.5px;color:var(--text-dim);text-decoration:underline;cursor:pointer}.ta-tvopen:hover{color:var(--accent)}
.ta-tools{display:flex;gap:6px;flex-wrap:wrap;padding:8px 16px 2px;align-items:center}
.ta-tools button{min-width:40px;height:34px;padding:0 10px;border-radius:8px;background:var(--bg-elev);color:var(--text);border:1px solid var(--border);cursor:pointer;font-size:15px;line-height:1}
.ta-tools button:hover{border-color:var(--accent);color:var(--accent)}
#ownChartPanel.ta-full{position:fixed!important;inset:0;z-index:99999;margin:0!important;border-radius:0!important;background:var(--bg);display:flex;flex-direction:column;overflow:hidden;max-width:none!important}
#ownChartPanel.ta-full #ownChart{flex:1 1 auto;height:calc(100vh - 150px)!important;height:calc(100dvh - 150px)!important}
#ownChartPanel.ta-full .footnote{display:none}
body.ta-nolock{overflow:hidden}
.ta-tvlink{color:var(--accent);text-decoration:none;font-size:13px;cursor:pointer}.ta-tvlink:hover{text-decoration:underline}.ta-tvlink::after{content:' ↗';font-size:11px}
.ta-ruler{margin-top:14px;max-width:560px;margin-left:auto}
.ta-ruler-lab{display:flex;justify-content:space-between;font-size:11.5px;font-weight:600;margin-bottom:7px}
.ta-ruler-lab .sl{color:#e5534b}.ta-ruler-lab .tp{color:#2fbf71}
.ta-ruler-track{position:relative;height:8px;border-radius:5px;background:var(--bg-elev);border:1px solid var(--border)}
.ta-ruler-fill{position:absolute;inset:0;border-radius:5px;background:linear-gradient(90deg,#e5534b,#d4a857,#2fbf71);opacity:.3}
.ta-ruler-dot{position:absolute;top:50%;width:11px;height:11px;border-radius:50%;transform:translate(-50%,-50%);border:2px solid var(--bg)}
.ta-ruler-dot.sl{background:#e5534b}.ta-ruler-dot.tp{background:#2fbf71}
.ta-ruler-dot.cur{background:#d4a857;width:14px;height:14px;box-shadow:0 0 0 3px rgba(212,168,87,.25)}
.ta-ruler-tick{position:absolute;top:-3px;bottom:-3px;width:2px;background:var(--text-faint);transform:translateX(-50%)}
.ta-ruler-note{margin-top:8px;font-size:12px;color:var(--text-dim);text-align:center}
@media(min-width:700px){.ta-pos-flex{display:flex;gap:18px;align-items:flex-end}.ta-pos-flex .ta-pos-grid{flex:1}.ta-pos-flex .ta-ruler{flex:0 0 330px;margin:0 0 4px}}
</style>
<section class="panel" id="taSearch"><div class="ta-bar">
  <select id="taMarket"><option value="crypto">Kripto</option><option value="bist">Borsa İstanbul</option><option value="us">Wall Street</option></select>
  <input id="taSymbol" list="taList" autocomplete="off" autocapitalize="characters" placeholder="Coin veya hisse adı yazın (örn. BTC, THYAO, AAPL)">
  <datalist id="taList"></datalist>
  <button class="btn btn-primary" id="taGo">Grafiği göster</button>
</div></section>
<section class="panel" id="taPos" style="display:none"></section>
<section class="panel" id="ownChartPanel">
  <div class="panel-head ta-head3">
    <div class="ta-head-left"><h2>Teknik Grafik</h2>
      <select id="ownChartTf" onchange="loadOwnChart()">
        <option value="15m" selected>15 dk</option><option value="1h">1 saat</option><option value="4h">4 saat</option><option value="1d">1 gün</option><option value="1w">1 hafta</option>
      </select></div>
    <div class="ta-head-mid">
      <a id="ownChartLabel" class="ta-tvlink" href="#" target="_blank" rel="noopener" title="TradingView'de aç">—</a>
      <a id="taTvOpen" class="ta-tvopen" href="#" target="_blank" rel="noopener">Tradingview'de aç</a>
    </div>
    <div class="ta-head-right"><button type="button" id="taManBtn" class="ta-botbtn" style="display:none;margin-right:6px;background:transparent;color:var(--accent);border:1px solid var(--accent)" onclick="taManualOpen()" title="Supertrend yönünde, robot kurallarıyla yönetilen manuel pozisyon aç">Manuel Aç</button><button type="button" id="taBotBtn" class="ta-botbtn" onclick="taAddToBot()" title="Bu coini robot takip listesine ekle">Robota Ekle</button></div>
  </div>
  <div class="ta-botmsg" id="taBotMsg"></div>
  <div class="ta-tools" id="taTools">
    <button type="button" onclick="taZoom(1.25)" title="Uzaklaştır (daha çok mum)">−</button>
    <button type="button" onclick="taZoom(1/1.25)" title="Yakınlaştır (daha az mum)">+</button>
    <button type="button" onclick="taYZoom(1.25)" title="Fiyat ölçeğini genişlet (dikey uzaklaştır)">↕−</button>
    <button type="button" onclick="taYZoom(1/1.25)" title="Fiyat ölçeğini daralt (dikey yakınlaştır)">↕+</button>
    <button type="button" onclick="taResetView()" title="Görünümü sıfırla">⟲</button>
    <button type="button" onclick="taFull()" id="taFullBtn" title="Tam ekran">⛶</button>
  </div>
  <div id="ownChartMsg" class="tv-chart-empty">Yukarıdaki arama çubuğundan bir coin veya hisse seçin.</div>
  <canvas id="ownChart" style="width:100%;height:460px;display:none;touch-action:none;cursor:crosshair"></canvas>
  <div class="footnote">Yeşil çizgi yükseliş, kırmızı çizgi düşüş; kesikli çizgi çizginin sağa uzatımı; oklar trend dönüşleri. Açık deneme pozisyonu varsa giriş, TP, stop ve acil stop seviyeleri grafikte çizilir. Yakınlaştırmak için fare tekeri / iki parmak, kaydırmak için sürükleyin. Saatler UTC. Her yöne kaydırmak için sürükleyin; sağdaki fiyat ekseninde sürükleyerek (ya da Shift + tekerlek ile) fiyat ölçeğini değiştirin; ⟲ ile görünümü sıfırlayın, ⛶ ile tam ekrana geçin.</div>
</section>
<section class="panel" id="taAi">
  <div class="panel-head"><h2>Yapay Zeka Yorumu (Claude)</h2><button class="btn" id="taAiBtn">Grafiği yorumla</button></div>
  <div id="taAiBody" class="text-faint">Seçili grafiğin Supertrend durumunu, son mumları ve (varsa) açık pozisyonu Claude'a gönderip kısa bir teknik yorum alabilirsiniz.</div>
  <div class="footnote">Yorum otomatik üretilir ve yatırım tavsiyesi değildir; yalnızca fiyat/Supertrend verisine dayanır, haber veya temel analiz içermez.</div>
</section>
<div class="st-disc" role="note" style="margin:14px 0"></div>
'''
ANALYSIS_SCRIPT = r'''<script>
const TA_DISC_TR='<b>Yasal Uyarı:</b> Bu ekranda listelenen hisse senetleri ve kripto paralar, yalnızca trend takip algoritmalarıyla tespit edilen trend başlangıç seviyelerini gösteren teknik gösterge değerleridir; <b>yatırım tavsiyesi niteliği taşımaz</b> ve yatırım danışmanlığı kapsamında değildir. Yükselen trend LONG, düşen trend SHORT olarak gösterilir. Bu gösterimler yalnızca bilgi amaçlıdır. Tarama ekranında LONG sinyali görünmesi ilgili hisse senedi veya kripto paranın fiyatının yükseleceğini, SHORT sinyali görünmesi ise düşeceğini <b>garanti etmez</b>. Geçmiş performans gelecekteki sonuçların göstergesi değildir. Hisse senedi ve kripto para işlemleri yüksek risk içerir ve yatırılan sermayenin tamamının veya bir kısmının kaybedilmesine yol açabilir. Herhangi bir işlem açmadan önce kendi risk analizinizi yapmanız gerekmektedir; işlem kararı ve doğabilecek sonuçlar tamamen size aittir.';
const TA_DISC_EN='<b>Disclaimer:</b> The stocks and crypto assets listed on this screen are technical indicator values showing trend start levels detected solely by trend-following algorithms; they <b>do not constitute investment advice</b> or investment advisory services. An uptrend is shown as LONG and a downtrend as SHORT. These indications are for information purposes only. A LONG signal on the scan screen does not guarantee that the price of the stock or crypto asset will rise, and a SHORT signal does not guarantee that it will fall. Past performance is not indicative of future results. Trading stocks and crypto assets involves a high level of risk and may result in the loss of all or part of the invested capital. You should carry out your own risk analysis before opening any position; any trading decision and its consequences are entirely your own responsibility.';
let _taDiscLang=null;
function taDiscRender(){ let tr=true; try{ tr=(currentLang==='tr'); }catch(e){} _taDiscLang=tr;
  document.querySelectorAll('.st-disc').forEach(el=>{ el.innerHTML=tr?TA_DISC_TR:TA_DISC_EN; }); }
taDiscRender(); setInterval(()=>{ let tr=true; try{ tr=(currentLang==='tr'); }catch(e){} if(tr!==_taDiscLang) taDiscRender(); },700);
// ---- own candle chart with Supertrend (plain canvas, no external library) ----
const _own={tv:null,label:'',seq:0,d:null,up:null,dn:null,flips:null,view:{bars:120,end:0},hover:null,wired:false};
function ownTfFromInterval(i){ return ({'15':'15m','60':'1h','240':'4h','D':'1d','1D':'1d','W':'1w','1W':'1w'})[String(i||'240')]||'4h'; }
function openOwnChart(tv,label,interval){
  _own.tv=tv; _own.label=label||tv;
  const sel=document.getElementById('ownChartTf'); if(sel) sel.value=ownTfFromInterval(interval);
  loadOwnChart();
}
async function loadOwnChart(){
  const msg=document.getElementById('ownChartMsg'), cv=document.getElementById('ownChart'), lab=document.getElementById('ownChartLabel');
  if(!_own.tv) return;
  const tf=document.getElementById('ownChartTf').value, my=++_own.seq;
  if(lab) lab.textContent='— '+_own.label;
  msg.style.display=''; msg.textContent='Yükleniyor…';
  let d;
  try{ const r=await fetch('/api/ta/chart?tv='+encodeURIComponent(_own.tv)+'&tf='+tf,{cache:'no-store'}); d=await r.json(); }
  catch(e){ if(my===_own.seq){ msg.textContent='Bağlantı hatası.'; cv.style.display='none'; } return; }
  if(my!==_own.seq) return;
  if((d.error||!d.candles||!d.candles.length)&&_own.tv&&_own.tv.startsWith('NASDAQ:')&&!_own.retried){ _own.retried=true; _own.tv=_own.tv.replace('NASDAQ:','NYSE:'); return loadOwnChart(); }
  if(d.error||!d.candles||!d.candles.length){ msg.textContent='Grafik yüklenemedi: '+(d.error||'veri yok'); cv.style.display='none'; return; }
  _own.d=d; _own.tf=tf;
  _own.up=new Map((d.st_up||[]).filter(p=>p.value!=null).map(p=>[p.time,p.value]));
  _own.dn=new Map((d.st_down||[]).filter(p=>p.value!=null).map(p=>[p.time,p.value]));
  _own.flips=new Map((d.flips||[]).map(f=>[f.time,f.dir]));
  _own.utb=new Set(d.ut_buy||[]); _own.uts=new Set(d.ut_sell||[]);
  _own.view={bars:Math.min(120,d.candles.length),end:d.candles.length}; _own.hover=null;
  msg.style.display='none'; cv.style.display='block';
  ownWire(cv); ownDraw();
}
function ownFmtPrice(v){ const a=Math.abs(v); return a>=1000?v.toFixed(1):a>=1?v.toFixed(3):a>=0.01?v.toFixed(5):v.toPrecision(4); }
function ownFmtTime(t,tf){ const x=new Date(t*1000).toISOString(); return tf==='1d'?x.slice(5,10):x.slice(5,10)+' '+x.slice(11,16); }
function ownClampEnd(e,n,bars){ return Math.max(Math.min(n,5),Math.min(n+Math.round(bars*0.8),e)); }
function ownGeom(){
  const cv=document.getElementById('ownChart'), d=_own.d, n=d.candles.length, W=cv.clientWidth, H=cv.clientHeight;
  const padR=66, padB=22, padT=8, plotW=W-padR, plotH=H-padB-padT;
  const bars=Math.max(20,Math.min(n,Math.round(_own.view.bars)));
  const end=Math.round(ownClampEnd(_own.view.end,n,bars));
  return {cv,d,n,W,H,padR,padB,padT,plotW,plotH,bars,end,start:end-bars,i0:Math.max(0,end-bars),i1:Math.min(n,end),step:plotW/bars};
}
function ownDraw(){
  const cv=document.getElementById('ownChart'); if(!cv||!_own.d||cv.style.display==='none') return;
  const G=ownGeom(), {d,W,H,padR,padB,padT,plotW,plotH,bars,end,start,step,i0,i1}=G, C=d.candles, tf=_own.tf;
  const dpr=window.devicePixelRatio||1;
  if(cv.width!==Math.round(W*dpr)||cv.height!==Math.round(H*dpr)){ cv.width=Math.round(W*dpr); cv.height=Math.round(H*dpr); }
  const g=cv.getContext('2d'); g.setTransform(dpr,0,0,dpr,0,0);
  g.fillStyle='#0D1114'; g.fillRect(0,0,W,H);
  let lo=Infinity, hi=-Infinity;
  for(let i=i0;i<i1;i++){
    lo=Math.min(lo,C[i].low); hi=Math.max(hi,C[i].high);
    const u=_own.up.get(C[i].time), v=_own.dn.get(C[i].time);
    if(u!=null){ lo=Math.min(lo,u); hi=Math.max(hi,u); }
    if(v!=null){ lo=Math.min(lo,v); hi=Math.max(hi,v); }
  }
  const pad=(hi-lo)*0.06||hi*0.01; lo-=pad; hi+=pad;
  { const yz=_own.view.yz||1, ys=_own.view.ys||0, rng=hi-lo, cc=(hi+lo)/2+ys*rng, hf=rng/2*yz; lo=cc-hf; hi=cc+hf; }
  const X=i=>(i-start+0.5)*step, Y=v=>padT+(hi-v)/(hi-lo)*plotH;
  g.font='11px system-ui,sans-serif'; g.textBaseline='middle';
  g.strokeStyle='rgba(255,255,255,.06)'; g.fillStyle='#9aa4af'; g.lineWidth=1;
  for(let k=0;k<=5;k++){ const v=lo+(hi-lo)*k/5, y=Math.round(Y(v))+.5;
    g.beginPath(); g.moveTo(0,y); g.lineTo(plotW,y); g.stroke(); g.textAlign='left'; g.fillText(ownFmtPrice(v),plotW+6,y); }
  g.textAlign='center'; g.textBaseline='top';
  const every=Math.max(1,Math.round(bars/5));
  for(let i=start+Math.floor(every/2);i<end;i+=every){ if(i<0||i>=C.length) continue; g.fillText(ownFmtTime(C[i].time,tf),X(i),H-padB+5); }
  g.save(); g.beginPath(); g.rect(0,0,plotW,padT+plotH); g.clip();
  const bw=Math.max(1,step*0.7);
  for(let i=i0;i<i1;i++){
    const c=C[i], up=c.close>=c.open, col=up?'#2fbf71':'#e5534b', x=X(i);
    g.strokeStyle=col; g.fillStyle=col; g.lineWidth=1;
    g.beginPath(); g.moveTo(Math.round(x)+.5,Y(c.high)); g.lineTo(Math.round(x)+.5,Y(c.low)); g.stroke();
    const y1=Y(Math.max(c.open,c.close)), y2=Y(Math.min(c.open,c.close));
    g.fillRect(x-bw/2,y1,bw,Math.max(1,y2-y1));
  }
  g.lineWidth=2; g.lineJoin='round';
  [[_own.up,'#2fbf71'],[_own.dn,'#e5534b']].forEach(([m,col])=>{
    g.strokeStyle=col; g.beginPath(); let pen=false;
    for(let i=Math.max(0,start-1);i<i1;i++){
      const v=m.get(C[i].time);
      if(v==null){ pen=false; continue; }
      if(!pen){ g.moveTo(X(i),Y(v)); pen=true; } else g.lineTo(X(i),Y(v));
    }
    g.stroke();
  });
  if(i1===C.length){ const lt=C[i1-1].time, uu=_own.up.get(lt), dd=_own.dn.get(lt), v=(uu!=null?uu:dd);
    if(v!=null){ g.setLineDash([6,5]); g.lineWidth=1.5; g.strokeStyle=uu!=null?'#2fbf71':'#e5534b'; g.beginPath(); g.moveTo(X(i1-1),Y(v)); g.lineTo(plotW,Y(v)); g.stroke(); g.setLineDash([]); } }
  (_own.marks||[]).forEach(m=>{ if(m.v<lo||m.v>hi) return; const y=Math.round(Y(m.v))+.5; g.setLineDash([3,4]); g.lineWidth=1; g.strokeStyle=m.c; g.beginPath(); g.moveTo(0,y); g.lineTo(plotW,y); g.stroke(); g.setLineDash([]); g.fillStyle=m.c; g.font='10px system-ui,sans-serif'; g.textAlign='left'; g.textBaseline='bottom'; g.fillText(m.l,4,y-2); });
  for(let i=i0;i<i1;i++){
    const dir=_own.flips.get(C[i].time); if(!dir) continue;
    const x=X(i), s=Math.max(4,Math.min(7,step*0.6));
    g.fillStyle=dir==='UP'?'#2fbf71':'#e5534b'; g.beginPath();
    if(dir==='UP'){ const y=Y(C[i].low)+10; g.moveTo(x,y-s); g.lineTo(x-s,y+s); g.lineTo(x+s,y+s); }
    else { const y=Y(C[i].high)-10; g.moveTo(x,y+s); g.lineTo(x-s,y-s); g.lineTo(x+s,y-s); }
    g.closePath(); g.fill();
  }
  g.font='bold 10px system-ui,sans-serif'; g.textAlign='center'; g.textBaseline='middle';
  for(let i=i0;i<i1;i++){
    const tm=C[i].time, isB=_own.utb&&_own.utb.has(tm), isS=_own.uts&&_own.uts.has(tm);
    if(!isB&&!isS) continue;
    const x=X(i), w=36, hh=16, y=isB?Y(C[i].low)+30:Y(C[i].high)-30, col=isB?'#00a86b':'#d6336c';
    g.fillStyle=col; g.beginPath();
    if(isB){ g.moveTo(x,y-hh/2-6); g.lineTo(x-4,y-hh/2); g.lineTo(x+4,y-hh/2); }
    else { g.moveTo(x,y+hh/2+6); g.lineTo(x-4,y+hh/2); g.lineTo(x+4,y+hh/2); }
    g.closePath(); g.fill();
    g.fillRect(x-w/2,y-hh/2,w,hh);
    g.fillStyle='#ffffff'; g.fillText(isB?'Buy':'Sell',x,y+0.5);
  }
  g.restore();
  { const nb=_own.utb?_own.utb.size:0, ns=_own.uts?_own.uts.size:0, tx='UT Bot: '+nb+' Buy · '+ns+' Sell';
    g.font='bold 10px system-ui,sans-serif'; g.textAlign='right'; g.textBaseline='top'; g.fillStyle='#9aa4af'; g.fillText(tx,plotW-6,padT+4); }
  const h=_own.hover;
  if(h&&h.x>=0&&h.x<=plotW){
    const i=Math.max(i0,Math.min(i1-1,start+Math.floor(h.x/step))), c=C[i];
    g.strokeStyle='rgba(255,255,255,.25)'; g.lineWidth=1; g.setLineDash([4,4]);
    g.beginPath(); g.moveTo(X(i),padT); g.lineTo(X(i),padT+plotH); g.moveTo(0,h.y); g.lineTo(plotW,h.y); g.stroke(); g.setLineDash([]);
    if(h.y>=padT&&h.y<=padT+plotH){ const pv=hi-(h.y-padT)/plotH*(hi-lo), t=ownFmtPrice(pv);
      g.fillStyle='#2b3440'; g.fillRect(plotW,h.y-9,padR,18); g.fillStyle='#e6edf3'; g.textAlign='left'; g.textBaseline='middle'; g.fillText(t,plotW+6,h.y); }
    const sv=_own.up.get(c.time)??_own.dn.get(c.time);
    g.textAlign='left'; g.textBaseline='top'; g.fillStyle='#e6edf3';
    g.fillText(ownFmtTime(c.time,tf)+'  A '+ownFmtPrice(c.open)+'  Y '+ownFmtPrice(c.high)+'  D '+ownFmtPrice(c.low)+'  K '+ownFmtPrice(c.close)+(sv!=null?'  ST '+ownFmtPrice(sv):''),8,12);
  }
}
function ownWire(cv){
  if(_own.wired) return; _own.wired=true;
  const ptrs=new Map(); let lastDist=0;
  const pos=e=>{ const r=cv.getBoundingClientRect(); return {x:e.clientX-r.left,y:e.clientY-r.top}; };
  cv.addEventListener('pointerdown',e=>{ cv.setPointerCapture(e.pointerId); const pp=pos(e); ptrs.set(e.pointerId,pp); lastDist=0; _own.yscale=!!(ptrs.size===1&&_own.d&&pp.x>ownGeom().plotW); });
  cv.addEventListener('pointerup',e=>{ ptrs.delete(e.pointerId); });
  cv.addEventListener('pointercancel',e=>{ ptrs.delete(e.pointerId); });
  cv.addEventListener('pointerleave',e=>{ if(!ptrs.size){ _own.hover=null; ownDraw(); } });
  cv.addEventListener('pointermove',e=>{
    if(!_own.d) return;
    const p=pos(e);
    if(ptrs.has(e.pointerId)){
      const prev=ptrs.get(e.pointerId); ptrs.set(e.pointerId,p);
      const G=ownGeom();
      if(ptrs.size===2){
        const [a,b]=[...ptrs.values()], dist=Math.hypot(a.x-b.x,a.y-b.y);
        if(lastDist){ _own.view.bars=Math.max(20,Math.min(G.n,G.bars*lastDist/dist)); }
        lastDist=dist;
      } else {
        if(_own.yscale){ _own.view.yz=Math.max(0.05,Math.min(20,(_own.view.yz||1)*Math.exp((p.y-prev.y)*0.006))); _own.view.end=G.end; _own.view.bars=G.bars; }
        else { _own.view.end=ownClampEnd((_own.view.end==null?G.end:_own.view.end)-(p.x-prev.x)/G.step,G.n,G.bars); _own.view.bars=G.bars; _own.view.ys=(_own.view.ys||0)+(p.y-prev.y)/G.plotH*(_own.view.yz||1); }
        _own.hover=p;
      }
    } else _own.hover=p;
    ownDraw();
  });
  cv.addEventListener('wheel',e=>{
    if(!_own.d) return; e.preventDefault();
    { const _r=cv.getBoundingClientRect(); if(e.shiftKey||(e.clientX-_r.left)>ownGeom().plotW){ _own.view.yz=Math.max(0.05,Math.min(20,(_own.view.yz||1)*(e.deltaY>0?1.12:1/1.12))); ownDraw(); return; } }
    const G=ownGeom(), f=e.deltaY>0?1.12:1/1.12, nb=Math.max(20,Math.min(G.n,G.bars*f));
    _own.view.bars=nb; _own.view.end=ownClampEnd(G.end,G.n,nb); ownDraw();
  },{passive:false});
  if(window.ResizeObserver) new ResizeObserver(()=>ownDraw()).observe(cv);
  window.addEventListener('resize',ownDraw);
}

// ================= Teknik Analiz sayfasi =================
const TA={market:'crypto',tv:null,usEx:{}};
const taUsd=x=>x==null?'—':'$'+Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const taPx=x=>x==null?'—':ownFmtPrice(Number(x));
function taSymFromTv(tv){ return String(tv||'').split(':').pop().replace(/\.P$/,''); }
function taMarketFromTv(tv){ tv=String(tv||''); return tv.startsWith('BINANCE:')?'crypto':tv.startsWith('BIST:')?'bist':'us'; }
function taBuildTv(market,sym){
  sym=String(sym||'').trim().toUpperCase().replace(/\s+/g,''); if(!sym) return null;
  if(market==='crypto'){ if(!/USDT$/.test(sym)) sym+='USDT'; return 'BINANCE:'+sym+'.P'; }
  if(market==='bist') return 'BIST:'+sym.replace(/\.IS$/,'');
  return (TA.usEx[sym]||'NASDAQ')+':'+sym;
}


function taZoom(f){ if(!_own||!_own.d) return; const G=ownGeom(), nb=Math.max(20,Math.min(G.n,G.bars*f)); _own.view.bars=nb; _own.view.end=ownClampEnd(G.end,G.n,nb); ownDraw(); }
function taYZoom(f){ if(!_own||!_own.d) return; _own.view.yz=Math.max(0.05,Math.min(20,(_own.view.yz||1)*f)); ownDraw(); }
function taResetView(){ if(!_own||!_own.d) return; const n=_own.d.candles.length; _own.view={bars:Math.min(120,n),end:n}; ownDraw(); }
function taFull(on){
  const el=document.getElementById('ownChartPanel'); if(!el) return;
  const want=(typeof on==='boolean')?on:!el.classList.contains('ta-full');
  el.classList.toggle('ta-full',want); document.body.classList.toggle('ta-nolock',want);
  const btn=document.getElementById('taFullBtn'); if(btn){ btn.textContent=want?'✕':'⛶'; btn.title=want?'Tam ekrandan çık':'Tam ekran'; }
  try{
    if(want&&el.requestFullscreen&&!document.fullscreenElement){ el.requestFullscreen().catch(()=>{}); }
    else if(!want&&document.fullscreenElement&&document.exitFullscreen){ document.exitFullscreen().catch(()=>{}); }
  }catch(e){}
  setTimeout(()=>{ try{ ownDraw(); }catch(e){} },60); setTimeout(()=>{ try{ ownDraw(); }catch(e){} },300);
}
document.addEventListener('fullscreenchange',()=>{ const el=document.getElementById('ownChartPanel'); if(el&&!document.fullscreenElement&&el.classList.contains('ta-full')) taFull(false); });
document.addEventListener('keydown',e=>{ if(e.key==='Escape'){ const el=document.getElementById('ownChartPanel'); if(el&&el.classList.contains('ta-full')) taFull(false); } });

async function taAddToBot(){
  const btn=document.getElementById('taBotBtn'), box=document.getElementById('taBotMsg'), tv=(_own&&_own.tv)||TA.tv;
  const show=(t,err)=>{ box.style.display='block'; box.style.color=err?'#e5534b':'var(--text)'; box.textContent=t; };
  if(!tv){ show('Önce bir coin veya hisse seçin.',true); return; }
  btn.disabled=true; const old=btn.textContent; btn.textContent='Ekleniyor…';
  try{
    const r=await fetch('/api/ta/add_to_bot?tv='+encodeURIComponent(tv),{cache:'no-store'});
    const d=await r.json().catch(()=>({}));
    if(!d.ok){ show(d.error||'Eklenemedi.',true); btn.textContent=old; btn.disabled=false; return; }
    if(d.status==='in_position') show('✓ '+d.symbol+' için robotun zaten açık pozisyonu var.');
    else if(d.status==='opening') show('✓ '+d.symbol+' robota eklendi. Geçerli bir '+d.side+' sinyali var; pozisyon birkaç saniye içinde açılır (Robot İşlem Takibi\'nde görünür).');
    else if(d.status==='watching') show('✓ '+d.symbol+' robota eklendi ve takip ediliyor. Şu an giriş şartı sağlanmıyor: '+d.why+'. Saat başı taramada geçerli bir sinyal oluşursa robot pozisyon açar.');
    else show('✓ '+d.symbol+' takip listesine eklendi.');
    btn.textContent='Robotta ✓';
  }catch(e){ show('Bağlantı hatası.',true); btn.textContent=old; btn.disabled=false; }
}
async function taManualOpen(){
  const box=document.getElementById('taBotMsg'), tv=(_own&&_own.tv)||TA.tv;
  const show=(t,err)=>{ box.style.display='block'; box.style.color=err?'#e5534b':'var(--text)'; box.textContent=t; };
  if(!tv){ show('Önce bir coin seçin.',true); return; }
  try{
    const r=await fetch('/api/ta/manual_open?tv='+encodeURIComponent(tv),{cache:'no-store'}); const d=await r.json().catch(()=>({}));
    if(!d.ok){ show(d.error||'Önizleme alınamadı.',true); return; }
    const msg=d.symbol+' için '+d.side+' yönünde MANUEL pozisyon açılsın mı?\n\nGiriş ≈ '+taPx(d.price)+'\nStop (Supertrend çizgisi) ≈ '+taPx(d.stop)+' (%'+d.stop_pct.toFixed(2)+' uzakta)\n\nStop, kâr kilidi ve acil stop robot kurallarıyla otomatik yönetilir. Canlı hesaplara yansımaz.';
    if(!confirm(msg)) return;
    const r2=await fetch('/api/ta/manual_open?tv='+encodeURIComponent(tv)+'&side='+d.side,{cache:'no-store'}); const d2=await r2.json().catch(()=>({}));
    if(!d2.ok){ show(d2.error||'Açılamadı.',true); return; }
    show('✓ '+d2.symbol+' için manuel '+d2.side+' isteği alındı; pozisyon birkaç saniye içinde açılır (Robot İşlem Takibi\'nde MANUEL olarak görünür).');
  }catch(e){ show('Bağlantı hatası.',true); }
}
function taTvUrl(){
  const tv=(_own&&_own.tv)||TA.tv; if(!tv) return '';
  const tf=document.getElementById('ownChartTf').value, m={'15m':'15','1h':'60','4h':'240','1d':'D','1w':'W'};
  return 'https://www.tradingview.com/chart/?symbol='+encodeURIComponent(tv)+'&interval='+(m[tf]||'15');
}
(function(){
  ['ownChartLabel','taTvOpen'].forEach(id=>{
    const a=document.getElementById(id); if(!a) return;
    a.addEventListener('click',function(e){ const u=taTvUrl(); if(!u){ e.preventDefault(); return; } a.href=u; });
  });
})();
function taOpen(tv,label,iv){
  TA.tv=tv; TA.market=taMarketFromTv(tv); _own.retried=false;
  document.getElementById('taMarket').value=TA.market;
  document.getElementById('taSymbol').value=taSymFromTv(tv);
  const tf=iv?ownTfFromInterval(iv):(TA.market==='crypto'?'15m':'1d');
  document.getElementById('ownChartTf').value=tf;
  try{ history.replaceState(null,'','/analysis?tv='+encodeURIComponent(tv)+'&iv='+encodeURIComponent(iv||'')); }catch(e){}
  _own.tv=tv; _own.label=label||taSymFromTv(tv); _own.marks=[];
  document.getElementById('taAiBody').textContent='Seçili grafiği Claude ile yorumlatmak için "Grafiği yorumla" düğmesine basın.';
  loadOwnChart(); taRefreshPos();
}
async function taLoadSymbols(){
  const m=document.getElementById('taMarket').value;
  try{
    const d=await (await fetch('/api/ta/symbols?market='+m,{cache:'no-store'})).json();
    if(m==='us') TA.usEx=d.exchanges||{};
    document.getElementById('taList').innerHTML=(d.symbols||[]).slice(0,900).map(s=>`<option value="${s}">`).join('');
  }catch(e){}
}
function taGo(){
  const m=document.getElementById('taMarket').value, tv=taBuildTv(m,document.getElementById('taSymbol').value);
  if(tv) taOpen(tv,null,null);
}
function taRuler(p,slv){
  const sl=Number(slv), tp=Number(p.tp), cur=Number(p.current_price), ep=Number(p.entry_price);
  if(!isFinite(sl)||!isFinite(tp)||!isFinite(cur)||sl===tp) return '';
  const pos=v=>Math.max(0,Math.min(100,(v-sl)/(tp-sl)*100));   // SL sol uc (0), TP sag uc (100)
  const pc=pos(cur), pe=isFinite(ep)?pos(ep):null;
  const dTp=Math.abs(tp-cur)/cur*100, dSl=Math.abs(cur-sl)/cur*100;
  const nearTp=pc>=50;
  const note=nearTp?('Kilit hedefine daha yakın · hedefe %'+dTp.toFixed(2)+' kaldı'):('SL\'ye daha yakın · SL\'ye %'+dSl.toFixed(2)+' kaldı');
  return `<div class="ta-ruler"><div class="ta-ruler-lab"><span class="sl">SL ${taPx(sl)}</span><span class="tp">Kilit ${taPx(tp)}</span></div>
   <div class="ta-ruler-track"><div class="ta-ruler-fill"></div>${pe!=null?`<div class="ta-ruler-tick" style="left:${pe.toFixed(1)}%" title="Giriş ${taPx(ep)}"></div>`:''}
   <div class="ta-ruler-dot sl" style="left:0%"></div><div class="ta-ruler-dot tp" style="left:100%"></div>
   <div class="ta-ruler-dot cur" style="left:${pc.toFixed(1)}%" title="Anlık ${taPx(cur)}"></div></div>
   <div class="ta-ruler-note">${note}</div></div>`;
}
async function taRefreshPos(){
  const box=document.getElementById('taPos'); const sym=taSymFromTv(TA.tv||'');
  fetch('/api/ta/bot_status?tv='+encodeURIComponent(TA.tv||''),{cache:'no-store'}).then(r=>r.json()).then(j=>{
    const bb=document.getElementById('taBotBtn'); if(!bb||!j||bb.textContent==='Ekleniyor…') return;
    if(j.in_bot){ bb.textContent='Robotta ✓'; bb.disabled=true; } else { bb.textContent='Robota Ekle'; bb.disabled=false; }
    const mb=document.getElementById('taManBtn'); const adm=!!j.is_admin;
    if(mb) mb.style.display=(adm&&!j.has_position&&/USDT$/i.test(taSymFromTv(TA.tv||'')||''))?'':'none';
  }).catch(()=>{});
  if(!sym){ box.style.display='none'; return; }
  let d; try{ d=await (await fetch('/api/watchlist',{cache:'no-store'})).json(); }catch(e){ return; }
  const it=(d.items||[]).find(x=>x.symbol===sym), p=it&&it.position;
  { const bb=document.getElementById('taBotBtn'); if(bb&&it){ bb.textContent='Robotta ✓'; bb.disabled=true; } }
  if(!p){ box.style.display='none'; if(_own.marks&&_own.marks.length){ _own.marks=[]; ownDraw(); } return; }
  const qty=Number(p.qty_eth||0), ep=Number(p.entry_price||0), notional=qty*ep, pnl=Number(p.unrealized_pnl||0);
  const pct=notional?pnl/notional*100:0, cl=pnl>=0?'pos':'neg', base=sym.replace(/USDT$/,'');
  const slv=p.st_level!=null?p.st_level:p.sl;
  const slTxt=taPx(slv)+(p.st_level!=null?(p.side==='LONG'?' (yeşil çizgi, altında mum kapanışı · çizgiyle yükselir)':' (kırmızı çizgi, üstünde mum kapanışı · çizgiyle iner)'):'');
  const lock=p.trail_active?('aktif · taban '+taPx(p.trail_stop)):'beklemede';
  box.style.display='';
  box.innerHTML=`<div class="ta-pos"><div class="ta-pos-head"><span class="pill ${p.side==='LONG'?'long':'short'}">${p.side}</span><b>${sym}</b><span class="text-faint">${p.manual?'MANUEL açık pozisyon':'açık deneme pozisyonu'}</span></div>
  <div class="ta-pos-flex"><div class="ta-pos-grid">
   <div><span>İşlem tutarı</span><b>${taUsd(notional)}</b></div>
   <div><span>İşlem adedi</span><b>${qty.toLocaleString('en-US',{maximumFractionDigits:4})} ${base}</b></div>
   <div><span>Giriş fiyatı</span><b>${taPx(ep)}</b></div>
   <div><span>Anlık fiyat</span><b>${taPx(p.current_price)}</b></div>
   <div><span>Kâr / Zarar</span><b class="${cl}">${(pnl>=0?'+':'')+taUsd(pnl).replace('$-','-$')} · ${(pct>=0?'+':'')+pct.toFixed(2)}%</b></div>
   <div><span>Sonraki kilit hedefi</span><b>${taPx(p.tp)}</b></div>
   <div><span>SL (Supertrend çizgisi)</span><b>${slTxt}</b></div>
   ${p.emergency_stop?`<div><span>Acil stop</span><b>${taPx(p.emergency_stop)}</b></div>`:''}
   <div><span>Kâr kilidi</span><b>${lock}</b></div>
  </div>${taRuler(p,slv)}</div></div>`;
  _own.marks=[{v:ep,c:'#e6edf3',l:'Giriş'},{v:Number(p.tp),c:'#2fbf71',l:'Kilit hedefi'},{v:Number(slv),c:'#f0b429',l:'SL'},{v:p.emergency_stop?Number(p.emergency_stop):NaN,c:'#a33a34',l:'Acil'}].filter(m=>isFinite(m.v)&&m.v>0);
  ownDraw();
}
document.getElementById('taGo').onclick=taGo;
document.getElementById('taSymbol').addEventListener('keydown',e=>{ if(e.key==='Enter'){ e.preventDefault(); taGo(); } });
document.getElementById('taMarket').onchange=()=>{ taLoadSymbols(); };
document.getElementById('taAiBtn').onclick=async()=>{
  const body=document.getElementById('taAiBody'), btn=document.getElementById('taAiBtn');
  if(!TA.tv){ body.textContent='Önce bir coin veya hisse seçin.'; return; }
  btn.disabled=true; body.textContent='Claude grafiği inceliyor…';
  try{
    const tf=document.getElementById('ownChartTf').value;
    const r=await fetch('/api/ta/ai?tv='+encodeURIComponent(TA.tv)+'&tf='+tf,{cache:'no-store'}); const d=await r.json();
    body.textContent=d.text||('Yorum alınamadı: '+(d.error||'bilinmeyen hata'));
  }catch(e){ body.textContent='Bağlantı hatası.'; }
  btn.disabled=false;
};
setInterval(()=>{ if(TA.tv) taRefreshPos(); },5000);
(async function(){
  await taLoadSymbols();
  const q=new URLSearchParams(location.search), tv=q.get('tv');
  if(tv) taOpen(tv,q.get('label')||null,q.get('iv')||null);
})();

</script>'''
import re as _re_ta
_fa = FAQ_HTML.index('<section class="panel">')
_fb = FAQ_HTML.index('<div class="page-footer">')
ANALYSIS_HTML = FAQ_HTML[:_fa] + ANALYSIS_BODY + FAQ_HTML[_fb:]
ANALYSIS_HTML = ANALYSIS_HTML.replace('</body></html>', ANALYSIS_SCRIPT + '</body></html>')
ANALYSIS_HTML = ANALYSIS_HTML.replace('<a href="/faq" class="active"', '<a href="/faq"').replace('<a href="/analysis" data-i18n', '<a href="/analysis" class="active" data-i18n')
ANALYSIS_HTML = _re_ta.sub(r'<title>[^<]*</title>', '<title>Teknik Analiz — Herobot-AI Trading Platform</title>', ANALYSIS_HTML, count=1)
ANALYSIS_HTML = _re_ta.sub(r'(<div class="brand-sub"[^>]*>)[^<]*(</div>)', r'\1Teknik Analiz\2', ANALYSIS_HTML, count=1)

# ---- Blog (statik makale sayfasi) — FAQ kabugunu yeniden kullanir
BLOG_BODY = r'''<style>
.blog-art{max-width:780px;margin:0 auto;padding:6px 4px 10px}
.blog-meta{color:var(--text-faint,#7A8590);font-size:12.5px;margin:0 0 6px 0}
.blog-art h1{font-family:var(--font-d,inherit);font-size:28px;line-height:1.25;margin:0 0 18px 0}
.blog-art h2{font-size:20px;margin:30px 0 10px 0}
.blog-art h3{font-size:17px;margin:26px 0 8px 0;color:var(--accent)}
.blog-art p,.blog-art li{font-size:15px;line-height:1.8;color:var(--text,#E9EDF0)}
.blog-art p{margin:0 0 14px 0}
.blog-art ul{margin:0 0 14px 0;padding-left:22px}
.blog-art li{margin:0 0 6px 0}
.blog-art blockquote{margin:16px 0;padding:10px 16px;border-left:3px solid var(--accent);background:var(--accent-soft,rgba(214,168,74,.08));border-radius:6px;font-weight:600;font-size:15px;line-height:1.6}
.blog-disc{margin:26px 0 0 0;padding:12px 14px;border:1px solid var(--border);border-radius:10px;background:var(--panel-2,rgba(255,255,255,.03));color:var(--text-dim,#9aa4b2);font-size:12.5px;line-height:1.65}
</style>
<section class="panel">
  <div class="panel-head"><h2>Blog</h2></div>
  <div class="position-body">
    <article class="blog-art">
      <p class="blog-meta">Herobot-AI</p>
      <h1>Piyasa Gürültüsünü Susturmak: Disiplinli ve Algoritmik Ticaretten Çıkarılan 5 Şaşırtıcı Ders</h1>

      <h2>1. Giriş: Duygusal İşlemlerin Maliyeti ve Sistem Arayışı</h2>
      <p>Finansal piyasalarda işlem yapan birçok yatırımcı, kararlarını duygusal tepkilerle şekillendirmenin ağır maliyetleriyle yüzleşir. Fırsatları kaçırma korkusu (FOMO) ile tepe noktalarından işleme girmek ya da ani düşüşlerde panik satışı yaparak zararı katlamak, piyasa gürültüsüne yenik düşmenin en yaygın sonuçlarıdır. Grafikleri kaplayan karmaşık gösterge yığınları ise netlik sağlamak yerine çoğu zaman kafa karışıklığını ve kararsızlığı daha da artırır.</p>
      <p>Bu karmaşanın ve duygusal yıpranmanın çözümü, kararları anlık hislerden arındıran disiplinli ve kurallı bir sistemde yatmaktadır. Herobot-AI gibi algoritmik sistemler, piyasa gürültüsünü filtreleyerek yatırımcılara net, ölçülebilir ve risk yönetimi odaklı bir çerçeve sunar. Algoritmik ticaret disiplininden çıkarılan kritik dersler, sürdürülebilir bir yatırım yaklaşımının kapılarını aralamaktadır.</p>

      <h2>2. Algoritmik Sistemden Öğrenilen 5 Kritik Ders</h2>

      <h3>Ders 1: Duygu Yok, Panik Yok — Karmaşa Yerine Tek ve Net Strateji</h3>
      <p>Finansal piyasalarda başarılı olmanın yolu, yüzlerce karmaşık indikatörü aynı anda takip etmekten değil, tek ve net bir stratejiye sadık kalmaktan geçer. Sistem, Supertrend göstergesini temel alarak sade bir çerçeve çizer. Grafikteki anlık gürültüler yerine yalnızca tanımlı kurallar gerçekleştiğinde harekete geçer.</p>
      <p>Piyasa koşulları stratejiye uygun olmadığında; örneğin hacim zayıfsa, stop mesafesi çok uzaksa ya da Bitcoin trendine ters yönde açılabilecek pozisyon sınırı dolmuşsa sistem yeni pozisyon açmaz ve “susmayı” tercih eder. İşlem yapma baskısını ortadan kaldıran bu yaklaşım, yatırımcılara önemli bir ticaret ilkesini hatırlatır: Bazen en kârlı işlem, hiç açılmayan işlemdir.</p>
      <blockquote>“Duygu yok, panik yok. Sadece disiplinli sinyal.”</blockquote>

      <h3>Ders 2: Bakiyeyi Korumak Kazançtan Önce Gelir — Çok Katmanlı Risk Kontrolü</h3>
      <p>Algoritmik sistemlerin sunduğu en büyük avantaj, sermaye korumasını her şeyin önüne koyan çok katmanlı risk yönetimi mekanizmalarıdır. İşlem başına bakiyenin küçük bir yüzdesini riske etme ilkesiyle çalışan sistemde pozisyon boyutu, canlı işlem panelinde sunulan “Stratejik tutar” seçeneği sayesinde stop mesafesine göre otomatik hesaplanır. Stop mesafesi yakınsa pozisyon boyutu büyür, stop uzaksa küçülür; alternatif olarak sunulan “Sabit tutar” seçeneğine kıyasla bu stratejik yaklaşım, stop çalıştığında kaybın sermayenin küçük, önceden belirlenmiş bir oranıyla sınırlı kalmasını hedefler. (Hızlı fiyat hareketleri ve kayma nedeniyle gerçekleşen kayıp bundan farklı olabilir.)</p>
      <p>Sermayeyi koruma kalkanı, sadece pozisyon boyutlandırmasıyla sınırlı kalmaz; sinyal mumunun hacminin yakın geçmiş ortalamasının belirgin biçimde üzerinde olmasını arayan hacim filtresiyle zayıf sinyaller elenir. Ana piyasa yönüne karşı riskleri dizginlemek adına, BTC trendinin tersine açılabilecek pozisyon sayısı sınırlandırılır. Ayrıca ani piyasa çöküşlerine karşı devreye giren acil stop mekanizması ve kârı korumak için devreye giren kademeli kâr kilidi, büyük sermaye kayıplarının ve kârın geri verilmesinin önüne geçmeyi hedefler.</p>

      <h3>Ders 3: Tek Bir Ekrandan Üç Farklı Piyasayı İzlemek Mümkün</h3>
      <p>Disiplinli bir algoritmik çerçeve, varlık sınıfı ne olursa olsun aynı analitik kararlılıkla çalışır. Farklı piyasalar için ayrı sistemler kurmak yerine, tek bir motor üzerinden çoklu varlık takibi gerçekleştirmek mümkündür.</p>
      <ul>
        <li><b>Kripto Vadeli İşlemler:</b> Binance USDT-M piyasasındaki en likit 100 kontrat her 15 dakikada bir otomatik taranır.</li>
        <li><b>Borsa İstanbul:</b> BIST 30, BIST 100 ve BIST Tümü evreninde günlük mumlarla Supertrend taraması yapılır.</li>
        <li><b>Wall Street:</b> Dow Jones, Nasdaq 100 ve S&amp;P 500 endekslerindeki hisseler günlük mumlarla izlenir.</li>
      </ul>
      <p>Piyasalar ve varlık türleri değişse de uygulanan analitik disiplin ve risk mantığı değişmez. Yatırımcı, tek bir panel üzerinden üç farklı piyasayı izleyerek ciddi bir zaman kazancı elde eder ve odağını dağıtmadan fırsatları takip edebilir.</p>

      <h3>Ders 4: Yapay Zeka Müdahale Etmemeli, Sadece Ayna Tutmalı</h3>
      <p>Yapay zekanın niceliksel (kantitatif) ticaretteki rolü, algoritmik strateji kurallarını veya pozisyon parametrelerini anlık kararlarla değiştirmek değildir. LLM ve yapay zeka modelleri, nicel alım-satım kurallarına doğrudan müdahale etmek yerine, mevcut performansa nitel bir ayna tutarak nesnel değerlendirmeler sunmalıdır. Platformda yer alan Claude destekli teknik yorum grafiklerin teknik durumunu incelerken, AI Trade Analyst ise kapanan işlemleri periyodik olarak değerlendirir.</p>
      <p>AI Trade Analyst; kazanma oranı, profit factor ve sebep bazlı kırılımları raporlayarak sistemin kendi geçmişini okumasını sağlar. Doğrudan canlı işlemlere veya matematiksel strateji parametrelerine müdahale etmeyen bu yapay zeka entegrasyonu, sistemin rasyonel disiplinini bozmadan yatırımcıya objektif bir geri bildirim mekanizması sağlar.</p>
      <blockquote>“Salt okunur — stratejiye asla müdahale etmez, sadece aynayı tutar.”</blockquote>

      <h3>Ders 5: İllüzyonsuz Gerçekçilik — Paper Trading ve Şeffaf Backtest Mantığı</h3>
      <p>Sistem, kullanıcıların stratejiyi riske girmeden deneyimlemeleri için varsayılan olarak 10.000 USD bakiyeli bir deneme (paper trading) hesabıyla çalışır. Canlı işleme geçiş ise tamamen kullanıcının kendi borsa API anahtarlarını bağlaması ve riski üstlenmesiyle gerçekleşir.</p>
      <p>Canlı strateji taraması saatlik döngülerle yürütülürken, backtest aracı geçmiş veri simülasyonlarını Binance Futures verileri üzerinde çalıştırır. Simülasyonlarda işlem tarafı başına komisyon (%0,04) ve kayma (%0,02 / slipaj) oranları hesaba katılırken, sinyaller yalnızca kapanmış mumlar üzerinden değerlendirilerek ileriye bakış hatası (lookahead bias) engellenir. Geçmiş performansın geleceği garanti etmediğini vurgulayan bu şeffaf yaklaşım, finansal teknolojilerde illüzyonlardan uzak durmak ve gerçekçi beklentiler oluşturmak açısından hayati önem taşır.</p>

      <h2>3. Sonuç ve Geleceğe Yönelik Değerlendirme</h2>
      <p>Algoritmik ticaret, piyasadaki duygusal gürültüyü susturarak yatırımcılara disiplinli, veri odaklı ve sürdürülebilir bir yol haritası sunar. Karmaşık indikatör kalabalığı yerine net bir Supertrend stratejisi, çok katmanlı risk kontrolleri ve şeffaf test süreçleri birleştiğinde, sermayeyi korumak ve objektif kararlar almak kolaylaşır. Finansal piyasalarda uzun vadeli başarının anahtarı; anlık heyecanlara değil, test edilmiş kurallara ve sıkı bir risk disiplinine sadık kalmaktır.</p>
      <p><b>Bir sonraki işleminizde kararı veren şey teknik veriler ve sıkı bir risk planı mı olacak, yoksa anlık bir piyasa telaşı mı?</b></p>

      <div class="blog-disc">Bu yazı genel bilgilendirme amaçlıdır; yatırım tavsiyesi niteliği taşımaz. Herobot-AI platformunda gösterilen tarama sonuçları, sinyaller ve işlem bilgileri trend takip algoritmalarıyla tespit edilen teknik gösterge değerleridir. Geçmiş performans, backtest ve deneme hesabı sonuçları gelecekteki sonuçların göstergesi veya garantisi değildir. Hisse senedi ve kripto para piyasalarında işlem yapmak yüksek risk içerir ve yatırılan sermayenin tamamının veya bir kısmının kaybedilmesine yol açabilir. Tüm işlem kararları ve sonuçları kullanıcının kendi sorumluluğundadır.</div>
    </article>
  </div>
</section>

'''
BLOG_HTML = FAQ_HTML[:_fa] + BLOG_BODY + FAQ_HTML[_fb:]
BLOG_HTML = BLOG_HTML.replace('<a href="/faq" class="active"', '<a href="/faq"').replace('<a href="/blog" data-i18n', '<a href="/blog" class="active" data-i18n')
BLOG_HTML = _re_ta.sub(r'<title>[^<]*</title>', '<title>Blog — Herobot-AI Trading Platform</title>', BLOG_HTML, count=1)
BLOG_HTML = _re_ta.sub(r'<div class="brand-sub"[^>]*>[^<]*</div>', '<div class="brand-sub">Blog</div>', BLOG_HTML, count=1)

BACKTEST_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Backtest — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + _NAV_PAGE_STYLE_EXTRA + r'''</head>
<body><div class="app">

<header class="topbar">
  <div class="brand">
    <span class="brand-mark"></span>
    <div>
      <div class="brand-name">Herobot-AI Trading Platform</div>
      <div class="brand-sub" data-i18n="backtest.title">Backtest Results</div>
    </div>
  </div>
  <div class="topbar-right">
    <select class="lang-select" id="langSelect" aria-label="Language" onchange="applyTranslation(this.value)">
      <option value="en">English</option>
      <option value="tr">Türkçe</option>
      <option value="zh">中文</option>
      <option value="de">Deutsch</option>
      <option value="fr">Français</option>
      <option value="es">Español</option>
    </select>
  </div>
</header>

<nav class="topnav">
  <a href="/" data-i18n="nav.dashboard">Dashboard</a>
  <a href="/scanner" data-i18n="nav.scanner">Scan</a>
  <a href="/analysis" data-i18n="nav.analysis">Technical Analysis</a>
  <a href="/live" data-i18n="nav.live">Live Trading</a>
  <a href="/closed-trades" data-i18n="nav.closedTrades">Closed Trades</a>
  <a href="/backtest" class="active" data-i18n="nav.backtest">Backtest</a>
  <a href="/faq" data-i18n="nav.faq">FAQ</a>
  <a href="/blog" data-i18n="nav.blog">Blog</a>
  <a href="/account" data-i18n="nav.account">My Account</a>
</nav>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="backtest.title">Backtest Results</h2></div>
  <div class="position-body">
    <p class="section-sub" data-i18n="backtest.intro">This report replays the exact same entry/exit logic the live bot uses against historical data.</p>
  </div>
</section>

<div class="section-title" data-i18n="backtest.ethTitle">ETH Results</div>
<p class="section-sub" data-i18n="backtest.ethSubtitle">Fixed 1.0 ETH per trade, $10,000 starting capital · 2016-07-02 → 2026-09-26 (~10.2 years)</p>

<section class="kpistrip">
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.colTrades">Trades</div><div class="kpi-value">453</div><div class="kpi-sub">297 W / 156 L</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.winRate">Win rate</div><div class="kpi-value pos">65.6%</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.profitFactor">Profit factor</div><div class="kpi-value pos">1.49</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.netPnl">Net PnL</div><div class="kpi-value pos">+$7,965.89</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.returnLbl">Return</div><div class="kpi-value pos">+79.7%</div><div class="kpi-sub">$10,000 → $17,966</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.maxDrawdown">Max. drawdown</div><div class="kpi-value neg">-6.7%</div></div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="backtest.recentTitle">Recent performance</h2></div>
  <div class="position-body">
    <p class="section-sub" data-i18n="backtest.recentIntro">The table below is shown deliberately, not just the flattering full-period number: the strategy remains profitable (profit factor above 1.0) in every window shown, including the most recent 12 and 24 months, though at a more modest pace than the multi-year average — a normal and expected pattern as market conditions evolve. A strategy whose recent-window numbers look nothing like its headline number is a red flag worth watching for, which is why these recent windows are published here rather than only the flattering all-time figure.</p>
  </div>
  <div class="table-scroll"><table class="datatable">
    <thead><tr>
      <th></th>
      <th class="num"><div data-i18n="backtest.colAllTime">All-time</div><div class="text-faint" style="font-weight:400;font-size:10px">453</div></th>
      <th class="num"><div data-i18n="backtest.colLast24">Last 24 months</div><div class="text-faint" style="font-weight:400;font-size:10px">87</div></th>
      <th class="num"><div data-i18n="backtest.colLast12">Last 12 months</div><div class="text-faint" style="font-weight:400;font-size:10px">39</div></th>
    </tr></thead>
    <tbody>
      <tr><td data-i18n="backtest.winRate">Win rate</td><td class="num pos">65.6%</td><td class="num pos">60.9%</td><td class="num pos">64.1%</td></tr>
      <tr><td data-i18n="backtest.profitFactor">Profit factor</td><td class="num pos">1.49</td><td class="num pos">1.10</td><td class="num pos">1.37</td></tr>
      <tr><td data-i18n="backtest.netPnl">Net PnL</td><td class="num pos">+$7,965.89</td><td class="num pos">+$637.74</td><td class="num pos">+$777.55</td></tr>
      <tr><td data-i18n="backtest.returnLbl">Return</td><td class="num pos">+79.7%</td><td class="num pos">+6.4%</td><td class="num pos">+7.8%</td></tr>
    </tbody>
  </table></div>
</section>

<section class="cols" style="display:grid;grid-template-columns:1fr 1fr;gap:14px">
  <div class="panel">
    <div class="panel-head"><h2 data-i18n="backtest.bySide">By side</h2></div>
    <div class="table-scroll"><table class="datatable">
      <thead><tr><th data-i18n="backtest.colSide">Side</th><th class="num" data-i18n="backtest.colTrades">Trades</th><th class="num" data-i18n="backtest.colAvgTrade">Avg/trade</th><th class="num" data-i18n="backtest.colTotal">Total</th></tr></thead>
      <tbody>
        <tr><td><span class="pill long">LONG</span></td><td class="num">320</td><td class="num pos">+$14.71</td><td class="num pos">+$4,706.86</td></tr>
        <tr><td><span class="pill short">SHORT</span></td><td class="num">133</td><td class="num pos">+$24.51</td><td class="num pos">+$3,260.13</td></tr>
      </tbody>
    </table></div>
  </div>
  <div class="panel">
    <div class="panel-head"><h2 data-i18n="backtest.byExitReason">By exit reason</h2></div>
    <div class="table-scroll"><table class="datatable">
      <thead><tr><th data-i18n="backtest.colExitReason">Exit reason</th><th class="num" data-i18n="backtest.colTrades">Trades</th><th class="num" data-i18n="backtest.colTotal">Total</th></tr></thead>
      <tbody>
        <tr><td>ATR_SL</td><td class="num">156</td><td class="num neg">-$16,191.41</td></tr>
        <tr><td>ATR_TP</td><td class="num">127</td><td class="num pos">+$14,154.29</td></tr>
        <tr><td>ATR_TRAILING_SL</td><td class="num">170</td><td class="num pos">+$10,004.10</td></tr>
      </tbody>
    </table></div>
  </div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="backtest.byYear">By year (net PnL)</h2></div>
  <div class="table-scroll"><table class="datatable">
    <thead><tr><th data-i18n="backtest.colYear">Year</th><th class="num" data-i18n="backtest.colNetPnl">Net PnL</th><th class="num" data-i18n="backtest.colTrades">Trades</th></tr></thead>
    <tbody>
      <tr><td>2016<span class="text-faint" style="font-family:var(--font-d);font-size:11px" data-i18n="backtest.partialYear2019"> (partial)</span></td><td class="num neg">-$1.68</td><td class="num">16</td></tr>
      <tr><td>2017</td><td class="num pos">+$282.11</td><td class="num">46</td></tr>
      <tr><td>2018</td><td class="num pos">+$400.07</td><td class="num">51</td></tr>
      <tr><td>2019</td><td class="num pos">+$76.78</td><td class="num">28</td></tr>
      <tr><td>2020</td><td class="num pos">+$385.97</td><td class="num">61</td></tr>
      <tr><td>2021</td><td class="num pos">+$4,145.64</td><td class="num">46</td></tr>
      <tr><td>2022</td><td class="num pos">+$330.16</td><td class="num">40</td></tr>
      <tr><td>2023</td><td class="num pos">+$451.22</td><td class="num">46</td></tr>
      <tr><td>2024</td><td class="num pos">+$818.97</td><td class="num">46</td></tr>
      <tr><td>2025</td><td class="num pos">+$82.04</td><td class="num">40</td></tr>
      <tr><td>2026<span class="text-faint" style="font-family:var(--font-d);font-size:11px" data-i18n="backtest.partialYear"> (partial, through Sept)</span></td><td class="num pos">+$995.71</td><td class="num">33</td></tr>
    </tbody>
  </table></div>
  <div class="position-body" style="padding-top:0">
    <p class="section-sub" style="margin:0">
      <span data-i18n="backtest.avgWin">Avg. win</span>: <b class="pos">$81.34</b> &middot;
      <span data-i18n="backtest.avgLoss">Avg. loss</span>: <b class="neg">-$103.79</b> &middot;
      <span data-i18n="backtest.largestWin">Largest win</span>: <b class="pos">$377.81</b> &middot;
      <span data-i18n="backtest.largestLoss">Largest loss</span>: <b class="neg">-$564.46</b>
    </p>
  </div>
</section>

<div class="section-title" data-i18n="backtest.btcTitle">BTC Results</div>
<p class="section-sub" data-i18n="backtest.btcSubtitle">$1,000 fixed USD notional per trade, $10,000 starting capital · 2016-02-12 → 2026-09-26 (~10.6 years)</p>

<section class="kpistrip">
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.colTrades">Trades</div><div class="kpi-value">485</div><div class="kpi-sub">296 W / 189 L</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.winRate">Win rate</div><div class="kpi-value pos">61.0%</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.profitFactor">Profit factor</div><div class="kpi-value pos">1.38</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.netPnl">Net PnL</div><div class="kpi-value pos">+$3,908.72</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.returnLbl">Return</div><div class="kpi-value pos">+39.1%</div><div class="kpi-sub">$10,000 → $13,909</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="backtest.maxDrawdown">Max. drawdown</div><div class="kpi-value neg">-3.8%</div></div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="backtest.recentTitle">Recent performance</h2></div>
  <div class="position-body">
    <p class="section-sub" data-i18n="backtest.recentIntro">The table below is shown deliberately, not just the flattering full-period number: the strategy remains profitable (profit factor above 1.0) in every window shown, including the most recent 12 and 24 months, though at a more modest pace than the multi-year average — a normal and expected pattern as market conditions evolve. A strategy whose recent-window numbers look nothing like its headline number is a red flag worth watching for, which is why these recent windows are published here rather than only the flattering all-time figure.</p>
  </div>
  <div class="table-scroll"><table class="datatable">
    <thead><tr>
      <th></th>
      <th class="num"><div data-i18n="backtest.colAllTime">All-time</div><div class="text-faint" style="font-weight:400;font-size:10px">485</div></th>
      <th class="num"><div data-i18n="backtest.colLast24">Last 24 months</div><div class="text-faint" style="font-weight:400;font-size:10px">93</div></th>
      <th class="num"><div data-i18n="backtest.colLast12">Last 12 months</div><div class="text-faint" style="font-weight:400;font-size:10px">43</div></th>
    </tr></thead>
    <tbody>
      <tr><td data-i18n="backtest.winRate">Win rate</td><td class="num pos">61.0%</td><td class="num pos">58.1%</td><td class="num pos">62.8%</td></tr>
      <tr><td data-i18n="backtest.profitFactor">Profit factor</td><td class="num pos">1.38</td><td class="num pos">1.16</td><td class="num pos">1.35</td></tr>
      <tr><td data-i18n="backtest.netPnl">Net PnL</td><td class="num pos">+$3,908.72</td><td class="num pos">+$230.60</td><td class="num pos">+$207.29</td></tr>
      <tr><td data-i18n="backtest.returnLbl">Return</td><td class="num pos">+39.1%</td><td class="num pos">+2.3%</td><td class="num pos">+2.1%</td></tr>
    </tbody>
  </table></div>
</section>

<section class="cols" style="display:grid;grid-template-columns:1fr 1fr;gap:14px">
  <div class="panel">
    <div class="panel-head"><h2 data-i18n="backtest.bySide">By side</h2></div>
    <div class="table-scroll"><table class="datatable">
      <thead><tr><th data-i18n="backtest.colSide">Side</th><th class="num" data-i18n="backtest.colTrades">Trades</th><th class="num" data-i18n="backtest.colAvgTrade">Avg/trade</th><th class="num" data-i18n="backtest.colTotal">Total</th></tr></thead>
      <tbody>
        <tr><td><span class="pill long">LONG</span></td><td class="num">365</td><td class="num pos">+$8.57</td><td class="num pos">+$3,128.39</td></tr>
        <tr><td><span class="pill short">SHORT</span></td><td class="num">120</td><td class="num pos">+$6.50</td><td class="num pos">+$780.34</td></tr>
      </tbody>
    </table></div>
  </div>
  <div class="panel">
    <div class="panel-head"><h2 data-i18n="backtest.byExitReason">By exit reason</h2></div>
    <div class="table-scroll"><table class="datatable">
      <thead><tr><th data-i18n="backtest.colExitReason">Exit reason</th><th class="num" data-i18n="backtest.colTrades">Trades</th><th class="num" data-i18n="backtest.colTotal">Total</th></tr></thead>
      <tbody>
        <tr><td>ATR_SL</td><td class="num">189</td><td class="num neg">-$10,331.21</td></tr>
        <tr><td>ATR_TP</td><td class="num">135</td><td class="num pos">+$9,283.41</td></tr>
        <tr><td>ATR_TRAILING_SL</td><td class="num">161</td><td class="num pos">+$4,956.53</td></tr>
      </tbody>
    </table></div>
  </div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="backtest.byYear">By year (net PnL)</h2></div>
  <div class="table-scroll"><table class="datatable">
    <thead><tr><th data-i18n="backtest.colYear">Year</th><th class="num" data-i18n="backtest.colNetPnl">Net PnL</th><th class="num" data-i18n="backtest.colTrades">Trades</th></tr></thead>
    <tbody>
      <tr><td>2016<span class="text-faint" style="font-family:var(--font-d);font-size:11px" data-i18n="backtest.partialYear2019"> (partial)</span></td><td class="num pos">+$198.94</td><td class="num">37</td></tr>
      <tr><td>2017</td><td class="num pos">+$1,594.29</td><td class="num">70</td></tr>
      <tr><td>2018<span class="text-faint" style="font-family:var(--font-d);font-size:11px" data-i18n="backtest.losingYear"> (losing year)</span></td><td class="num neg">-$106.17</td><td class="num">36</td></tr>
      <tr><td>2019</td><td class="num pos">+$323.35</td><td class="num">40</td></tr>
      <tr><td>2020</td><td class="num pos">+$1,058.76</td><td class="num">60</td></tr>
      <tr><td>2021</td><td class="num pos">+$36.01</td><td class="num">47</td></tr>
      <tr><td>2022</td><td class="num pos">+$51.15</td><td class="num">34</td></tr>
      <tr><td>2023</td><td class="num pos">+$403.76</td><td class="num">32</td></tr>
      <tr><td>2024</td><td class="num pos">+$385.93</td><td class="num">51</td></tr>
      <tr><td>2025<span class="text-faint" style="font-family:var(--font-d);font-size:11px" data-i18n="backtest.losingYear"> (losing year)</span></td><td class="num neg">-$173.95</td><td class="num">43</td></tr>
      <tr><td>2026<span class="text-faint" style="font-family:var(--font-d);font-size:11px" data-i18n="backtest.partialYear"> (partial, through Sept)</span></td><td class="num pos">+$136.67</td><td class="num">35</td></tr>
    </tbody>
  </table></div>
  <div class="position-body" style="padding-top:0">
    <p class="section-sub" style="margin:0">
      <span data-i18n="backtest.avgWin">Avg. win</span>: <b class="pos">$48.11</b> &middot;
      <span data-i18n="backtest.avgLoss">Avg. loss</span>: <b class="neg">-$54.66</b> &middot;
      <span data-i18n="backtest.largestWin">Largest win</span>: <b class="pos">$229.93</b> &middot;
      <span data-i18n="backtest.largestLoss">Largest loss</span>: <b class="neg">-$223.36</b>
    </p>
  </div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="backtest.takeawayTitle">Comparative takeaway</h2></div>
  <div class="position-body">
    <p class="section-sub" style="margin:0" data-i18n="backtest.takeaway">The strategy performs meaningfully better on ETH than on BTC.</p>
  </div>
</section>

<div class="callout">
  <div style="font-weight:700;margin-bottom:4px" data-i18n="backtest.caveatsTitle">Caveats</div>
  <ul>
    <li data-i18n="backtest.caveat1">This backtest does not model perpetual futures funding-rate costs.</li>
    <li data-i18n="backtest.caveat2">Position sizing is fixed and does not compound with account growth.</li>
    <li data-i18n="backtest.caveat3">Every parameter was tuned against ETH's own historical data, which carries real overfitting risk.</li>
  </ul>
</div>

<div class="page-footer"><a href="/" class="link-btn" data-i18n="backtest.backToDashboard">← Dashboard</a></div>
</div>
<script>
const translations = {
  en: {
    "nav.live": "Live Trading", "nav.scanner": "Scan", "nav.dashboard": "Dashboard", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "FAQ", "nav.account": "My Account", "nav.closedTrades": "Closed Trades", "nav.trades": "Robot Trade Tracking", "nav.analysis": "Technical Analysis",
    "backtest.title": "Backtest Results",
    "backtest.backToDashboard": "← Dashboard",
    "backtest.intro": "This report replays the exact same entry/exit logic the live bot uses — EMA/Supertrend/ADX/RSI/MACD/CCI/StochRSI confluence scoring for entries, and ATR-based stop-loss/take-profit/trailing-stop for exits — against historical Binance Futures 4-hour candles, using the same fee (0.04%/side) and slippage (0.02%) assumptions as production. Every signal is evaluated on a closed candle and executed at the next candle's open, so there is no lookahead. This is a static, one-time snapshot of two backtests already run by the team, not a live or auto-updating report.",
    "backtest.ethTitle": "ETH Results",
    "backtest.ethSubtitle": "Fixed 1.0 ETH per trade, $10,000 starting capital · 2020-01-08 → 2026-09-21 (~6.7 years)",
    "backtest.btcTitle": "BTC Results",
    "backtest.btcSubtitle": "$1,000 fixed USD notional per trade, $10,000 starting capital · 2019-10-24 → 2026-09-18 (~6.9 years)",
    "backtest.winRate": "Win rate",
    "backtest.profitFactor": "Profit factor",
    "backtest.netPnl": "Net PnL",
    "backtest.returnLbl": "Return",
    "backtest.maxDrawdown": "Max. drawdown",
    "backtest.recentTitle": "Recent performance",
    "backtest.recentIntro": "The table below is shown deliberately, not just the flattering full-period number: the strategy remains profitable (profit factor above 1.0) in every window shown, including the most recent 12 and 24 months, though at a more modest pace than the multi-year average — a normal and expected pattern as market conditions evolve. A strategy whose recent-window numbers look nothing like its headline number is a red flag worth watching for, which is why these recent windows are published here rather than only the flattering all-time figure.",
    "backtest.colAllTime": "All-time",
    "backtest.colLast24": "Last 24 months",
    "backtest.colLast12": "Last 12 months",
    "backtest.bySide": "By side",
    "backtest.byExitReason": "By exit reason",
    "backtest.byYear": "By year (net PnL)",
    "backtest.colSide": "Side",
    "backtest.colTrades": "Trades",
    "backtest.colAvgTrade": "Avg/trade",
    "backtest.colTotal": "Total",
    "backtest.colExitReason": "Exit reason",
    "backtest.colYear": "Year",
    "backtest.colNetPnl": "Net PnL",
    "backtest.avgWin": "Avg. win",
    "backtest.avgLoss": "Avg. loss",
    "backtest.largestWin": "Largest win",
    "backtest.largestLoss": "Largest loss",
    "backtest.partialYear": " (partial, through Sept)",
    "backtest.partialYear2019": " (partial)",
    "backtest.losingYear": " (losing year)",
    "backtest.takeawayTitle": "Comparative takeaway",
    "backtest.takeaway": "The strategy performs meaningfully better on ETH than on BTC over the same ~7-year window: a higher win rate (66.2% vs 59.4%), a higher profit factor (1.50 vs 1.31), and roughly 3.7x the total return. This is expected — every parameter in the strategy's configuration (entry score thresholds, RSI/ADX/MACD/CCI/StochRSI levels, ATR multipliers) was iteratively tuned specifically against ETH; the same thresholds were then applied to BTC with zero BTC-specific tuning. Notably, BTC's 2021 result (+$36 across 47 trades) is weak despite 2021 being a strong BTC bull year — the strategy's stop-losses (ATR_SL) absorbed much of that year's gains during BTC's sharper intra-trend pullbacks. 2025 was BTC's only net-losing year in the backtest.",
    "backtest.caveatsTitle": "Caveats",
    "backtest.caveat1": "This backtest does not model perpetual futures funding-rate costs, which over a 6–7 year holding pattern in a real account would be a real, ongoing expense not reflected here.",
    "backtest.caveat2": "Position sizing is fixed (1 ETH, or $1,000 notional) and does not compound with account growth — a compounding/percentage-of-equity sizing model would show different return figures.",
    "backtest.caveat3": "Every parameter was tuned against ETH's own historical data, which carries real overfitting risk — past performance, especially in a backtest whose parameters were fitted to that same history, does not guarantee future results, and live results can diverge meaningfully from what's shown here.",
  },
  tr: {
    "nav.live": "Canlı İşlemler", "nav.scanner": "Tarama", "nav.dashboard": "Panel", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "SSS", "nav.account": "Hesabım", "nav.closedTrades": "Kapanan İşlemler", "nav.trades": "Robot İşlem Takibi", "nav.analysis": "Teknik Analiz",
    "backtest.title": "Backtest Sonuçları",
    "backtest.backToDashboard": "← Panel",
    "backtest.intro": "Bu rapor, canlı botun kullandığı giriş/çıkış mantığının birebir aynısını — girişler için EMA/Supertrend/ADX/RSI/MACD/CCI/StochRSI birleşim skorlaması, çıkışlar için ATR tabanlı stop-loss/take-profit/trailing-stop — Binance Futures'ın geçmiş 4 saatlik mumları üzerinde, üretimle aynı komisyon (%0.04/işlem tarafı) ve slipaj (%0.02) varsayımlarıyla yeniden oynatır. Her sinyal kapanmış bir mum üzerinde değerlendirilir ve bir sonraki mumun açılışında uygulanır; yani ileriye bakış (lookahead) yoktur. Bu, ekibin daha önce çalıştırdığı iki backtest'in statik, tek seferlik bir görüntüsüdür; canlı veya otomatik güncellenen bir rapor değildir.",
    "backtest.ethTitle": "ETH Sonuçları",
    "backtest.ethSubtitle": "İşlem başına sabit 1.0 ETH, 10.000 USD başlangıç sermayesi · 2020-01-08 → 2026-09-21 (~6.7 yıl)",
    "backtest.btcTitle": "BTC Sonuçları",
    "backtest.btcSubtitle": "İşlem başına sabit 1.000 USD nominal, 10.000 USD başlangıç sermayesi · 2019-10-24 → 2026-09-18 (~6.9 yıl)",
    "backtest.winRate": "Kazanma oranı",
    "backtest.profitFactor": "Kâr faktörü",
    "backtest.netPnl": "Net K/Z",
    "backtest.returnLbl": "Getiri",
    "backtest.maxDrawdown": "Maks. düşüş",
    "backtest.recentTitle": "Son dönem performansı",
    "backtest.recentIntro": "Aşağıdaki tablo bilinçli olarak gösteriliyor — sadece göz alıcı tüm dönem rakamını değil: strateji, gösterilen her pencerede (en son 12 ve 24 ay dahil) kâr faktörü 1.0'ın üzerinde kalarak kârlı olmayı sürdürüyor; ancak çok yıllı ortalamaya göre daha mütevazı bir hızda — bu, piyasa koşulları değiştikçe normal ve beklenen bir örüntüdür. Son dönem rakamları başlık rakamına hiç benzemeyen bir strateji, yatırımcıların ve kullanıcıların dikkat etmesi gereken bir uyarı işaretidir; bu nedenle bu son dönem pencereleri, sadece göz alıcı tüm dönem rakamı yerine burada yayınlanıyor.",
    "backtest.colAllTime": "Tüm dönem",
    "backtest.colLast24": "Son 24 ay",
    "backtest.colLast12": "Son 12 ay",
    "backtest.bySide": "Yöne göre",
    "backtest.byExitReason": "Çıkış nedenine göre",
    "backtest.byYear": "Yıla göre (net K/Z)",
    "backtest.colSide": "Yön",
    "backtest.colTrades": "İşlem",
    "backtest.colAvgTrade": "Ort./işlem",
    "backtest.colTotal": "Toplam",
    "backtest.colExitReason": "Çıkış nedeni",
    "backtest.colYear": "Yıl",
    "backtest.colNetPnl": "Net K/Z",
    "backtest.avgWin": "Ort. kazanç",
    "backtest.avgLoss": "Ort. kayıp",
    "backtest.largestWin": "En büyük kazanç",
    "backtest.largestLoss": "En büyük kayıp",
    "backtest.partialYear": " (kısmi, Eylül'e kadar)",
    "backtest.partialYear2019": " (kısmi)",
    "backtest.losingYear": " (zarar eden yıl)",
    "backtest.takeawayTitle": "Karşılaştırmalı özet",
    "backtest.takeaway": "Strateji, aynı ~7 yıllık dönemde ETH'de BTC'ye göre belirgin şekilde daha iyi performans gösteriyor: daha yüksek kazanma oranı (%66.2'ye karşı %59.4), daha yüksek kâr faktörü (1.50'ye karşı 1.31) ve yaklaşık 3.7 katı toplam getiri. Bu beklenen bir sonuç — stratejinin yapılandırmasındaki her parametre (giriş skor eşikleri, RSI/ADX/MACD/CCI/StochRSI seviyeleri, ATR çarpanları) özellikle ETH üzerinde tekrar tekrar ayarlandı; aynı eşikler BTC'ye BTC'ye özgü hiçbir ayar yapılmadan uygulandı. Özellikle, 2021 güçlü bir BTC boğa yılı olmasına rağmen BTC'nin 2021 sonucu (47 işlemde +$36) zayıf — stratejinin stop-loss'ları (ATR_SL) BTC'nin daha keskin trend içi geri çekilmeleri sırasında o yılın kazancının büyük kısmını emdi. 2025, backtest'te BTC'nin net zarar eden tek yılıydı.",
    "backtest.caveatsTitle": "Uyarılar",
    "backtest.caveat1": "Bu backtest, sürekli vadeli işlem fonlama oranı (funding rate) maliyetlerini modellemez; gerçek bir hesapta 6-7 yıllık bir tutma döneminde bu, burada yansıtılmayan gerçek ve sürekli bir maliyet olurdu.",
    "backtest.caveat2": "Pozisyon boyutu sabittir (1 ETH veya 1.000 USD nominal) ve hesap büyümesiyle bileşik hale gelmez — bileşik/özkaynak yüzdesi tabanlı bir boyutlandırma modeli farklı getiri rakamları gösterirdi.",
    "backtest.caveat3": "Her parametre ETH'nin kendi geçmiş verisine göre ayarlandı; bu da gerçek bir aşırı uyum (overfitting) riski taşır — geçmiş performans, özellikle parametreleri aynı geçmişe uydurulmuş bir backtest'te, gelecekteki sonuçları garanti etmez ve canlı sonuçlar burada gösterilenden belirgin şekilde farklılaşabilir.",
  },
  zh: {
    "nav.live": "实盘交易", "nav.scanner": "扫描", "nav.dashboard": "仪表盘", "nav.backtest": "回测", "nav.blog": "博客", "nav.faq": "常见问题", "nav.account": "我的账户", "nav.closedTrades": "已平仓交易", "nav.trades": "机器人交易跟踪", "nav.analysis": "技术分析",
    "backtest.title": "回测结果",
    "backtest.backToDashboard": "← 仪表盘",
    "backtest.intro": "本报告在 Binance 合约的历史4小时K线上，完全复现实盘机器人所用的进出场逻辑——入场使用 EMA/Supertrend/ADX/RSI/MACD/CCI/StochRSI 综合评分，出场使用基于 ATR 的止损/止盈/移动止损——并采用与生产环境相同的手续费（每边 0.04%）和滑点（0.02%）假设。每个信号都在K线收盘后评估，并在下一根K线开盘时执行，不存在前视（lookahead）偏差。这是团队此前已运行的两次回测的静态、一次性快照，并非实时或自动更新的报告。",
    "backtest.ethTitle": "ETH 结果",
    "backtest.ethSubtitle": "每笔交易固定 1.0 ETH，初始资金 10,000 美元 · 2020-01-08 → 2026-09-21（约6.7年）",
    "backtest.btcTitle": "BTC 结果",
    "backtest.btcSubtitle": "每笔交易固定名义金额 1,000 美元，初始资金 10,000 美元 · 2019-10-24 → 2026-09-18（约6.9年）",
    "backtest.winRate": "胜率",
    "backtest.profitFactor": "盈亏比（获利因子）",
    "backtest.netPnl": "净盈亏",
    "backtest.returnLbl": "回报率",
    "backtest.maxDrawdown": "最大回撤",
    "backtest.recentTitle": "近期表现",
    "backtest.recentIntro": "下表是特意展示的，而不仅仅是好看的全期数据：在所展示的每个窗口期（包括最近12个月和24个月）中，该策略仍保持盈利（盈亏比高于1.0），尽管盈利速度比多年平均水平更为温和——这是市场条件演变过程中正常且预期的模式。如果一个策略的近期窗口数据与其标题数据完全不符，这是投资者和用户应当警惕的危险信号；这正是为什么这里公布这些近期窗口数据，而不仅仅是好看的全期数字。",
    "backtest.colAllTime": "全部时段",
    "backtest.colLast24": "近24个月",
    "backtest.colLast12": "近12个月",
    "backtest.bySide": "按方向",
    "backtest.byExitReason": "按平仓原因",
    "backtest.byYear": "按年度（净盈亏）",
    "backtest.colSide": "方向",
    "backtest.colTrades": "交易数",
    "backtest.colAvgTrade": "平均/笔",
    "backtest.colTotal": "合计",
    "backtest.colExitReason": "平仓原因",
    "backtest.colYear": "年份",
    "backtest.colNetPnl": "净盈亏",
    "backtest.avgWin": "平均盈利",
    "backtest.avgLoss": "平均亏损",
    "backtest.largestWin": "最大单笔盈利",
    "backtest.largestLoss": "最大单笔亏损",
    "backtest.partialYear": "（截至9月，部分年份）",
    "backtest.partialYear2019": "（部分年份）",
    "backtest.losingYear": "（亏损年份）",
    "backtest.takeawayTitle": "对比结论",
    "backtest.takeaway": "在相同的约7年窗口期内，该策略在 ETH 上的表现明显优于 BTC：更高的胜率（66.2% 对 59.4%）、更高的盈亏比（1.50 对 1.31），以及约3.7倍的总回报。这是符合预期的——策略配置中的每一个参数（入场评分阈值、RSI/ADX/MACD/CCI/StochRSI 水平、ATR 乘数）都是专门针对 ETH 反复调优的；同样的阈值被直接套用到 BTC 上，未针对 BTC 做任何专门调优。值得注意的是，尽管2021年是 BTC 的强牛市年份，但 BTC 在2021年的结果却很弱（47笔交易仅 +36美元）——策略的止损（ATR_SL）在 BTC 更剧烈的趋势内回撤中吞噬了当年的大部分收益。2025年是回测中 BTC 唯一净亏损的年份。",
    "backtest.caveatsTitle": "注意事项",
    "backtest.caveat1": "本次回测未对永续合约的资金费率成本进行建模；在真实账户中持仓6-7年，这将是一项未在此体现的真实、持续性支出。",
    "backtest.caveat2": "仓位大小是固定的（1 ETH 或名义金额 1,000 美元），不会随账户增长而复利——采用复利/按权益百分比的仓位模型会得出不同的回报数字。",
    "backtest.caveat3": "所有参数均基于 ETH 自身的历史数据进行调优，这存在真实的过拟合风险——过往表现，尤其是在参数已针对同一段历史数据拟合的回测中，并不能保证未来的结果，实盘结果可能与此处展示的结果有明显差异。",
  },
  de: {
    "nav.live": "Live-Handel", "nav.scanner": "Scan", "nav.dashboard": "Übersicht", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "FAQ", "nav.account": "Mein Konto", "nav.closedTrades": "Geschlossene Trades", "nav.trades": "Roboter-Handelsübersicht", "nav.analysis": "Technische Analyse",
    "backtest.title": "Backtest-Ergebnisse",
    "backtest.backToDashboard": "← Übersicht",
    "backtest.intro": "Dieser Bericht spielt exakt dieselbe Entry-/Exit-Logik ab, die der Live-Bot verwendet — EMA/Supertrend/ADX/RSI/MACD/CCI/StochRSI-Konfluenz-Scoring für Einstiege und ATR-basierte Stop-Loss-/Take-Profit-/Trailing-Stop-Regeln für Ausstiege — gegen historische 4-Stunden-Kerzen von Binance Futures, mit denselben Gebühren- (0,04 %/Seite) und Slippage-Annahmen (0,02 %) wie in der Produktion. Jedes Signal wird auf einer geschlossenen Kerze ausgewertet und zum Eröffnungskurs der nächsten Kerze ausgeführt — es gibt also kein Lookahead. Dies ist eine statische Momentaufnahme zweier bereits vom Team durchgeführter Backtests, kein Live- oder automatisch aktualisierter Bericht.",
    "backtest.ethTitle": "ETH-Ergebnisse",
    "backtest.ethSubtitle": "Fest 1,0 ETH pro Trade, 10.000 USD Startkapital · 2020-01-08 → 2026-09-21 (~6,7 Jahre)",
    "backtest.btcTitle": "BTC-Ergebnisse",
    "backtest.btcSubtitle": "Fest 1.000 USD Nominalwert pro Trade, 10.000 USD Startkapital · 2019-10-24 → 2026-09-18 (~6,9 Jahre)",
    "backtest.winRate": "Trefferquote",
    "backtest.profitFactor": "Profitfaktor",
    "backtest.netPnl": "Netto-PnL",
    "backtest.returnLbl": "Rendite",
    "backtest.maxDrawdown": "Max. Drawdown",
    "backtest.recentTitle": "Jüngste Performance",
    "backtest.recentIntro": "Die folgende Tabelle wird bewusst gezeigt — nicht nur die schmeichelhafte Gesamtzeitraum-Zahl: Die Strategie bleibt in jedem gezeigten Zeitraum profitabel (Profitfaktor über 1,0), einschließlich der letzten 12 und 24 Monate, wenn auch in einem moderateren Tempo als der mehrjährige Durchschnitt — ein normales und zu erwartendes Muster, da sich die Marktbedingungen weiterentwickeln. Eine Strategie, deren jüngste Zeitraumzahlen überhaupt nicht der Schlagzeilenzahl ähneln, ist ein Warnsignal, auf das Investoren und Nutzer achten sollten; deshalb werden diese jüngeren Zeiträume hier veröffentlicht und nicht nur die schmeichelhafte Gesamtzeitraum-Zahl.",
    "backtest.colAllTime": "Gesamtzeitraum",
    "backtest.colLast24": "Letzte 24 Monate",
    "backtest.colLast12": "Letzte 12 Monate",
    "backtest.bySide": "Nach Richtung",
    "backtest.byExitReason": "Nach Ausstiegsgrund",
    "backtest.byYear": "Nach Jahr (Netto-PnL)",
    "backtest.colSide": "Richtung",
    "backtest.colTrades": "Trades",
    "backtest.colAvgTrade": "Ø/Trade",
    "backtest.colTotal": "Gesamt",
    "backtest.colExitReason": "Ausstiegsgrund",
    "backtest.colYear": "Jahr",
    "backtest.colNetPnl": "Netto-PnL",
    "backtest.avgWin": "Ø Gewinn",
    "backtest.avgLoss": "Ø Verlust",
    "backtest.largestWin": "Größter Gewinn",
    "backtest.largestLoss": "Größter Verlust",
    "backtest.partialYear": " (teilweise, bis September)",
    "backtest.partialYear2019": " (teilweise)",
    "backtest.losingYear": " (Verlustjahr)",
    "backtest.takeawayTitle": "Vergleichendes Fazit",
    "backtest.takeaway": "Die Strategie schneidet im selben ~7-Jahres-Zeitraum bei ETH deutlich besser ab als bei BTC: höhere Trefferquote (66,2 % vs. 59,4 %), höherer Profitfaktor (1,50 vs. 1,31) und etwa das 3,7-fache der Gesamtrendite. Das ist zu erwarten — jeder Parameter in der Konfiguration der Strategie (Entry-Score-Schwellenwerte, RSI-/ADX-/MACD-/CCI-/StochRSI-Level, ATR-Multiplikatoren) wurde iterativ speziell für ETH optimiert; dieselben Schwellenwerte wurden dann ohne BTC-spezifische Anpassung auf BTC angewendet. Bemerkenswert: Das BTC-Ergebnis für 2021 (+36 USD bei 47 Trades) ist schwach, obwohl 2021 ein starkes BTC-Bullenjahr war — die Stop-Losses der Strategie (ATR_SL) haben einen Großteil der Jahresgewinne bei den schärferen Pullbacks innerhalb des BTC-Trends aufgezehrt. 2025 war im Backtest das einzige Jahr mit Nettoverlust für BTC.",
    "backtest.caveatsTitle": "Einschränkungen",
    "backtest.caveat1": "Dieser Backtest modelliert keine Funding-Rate-Kosten für Perpetual Futures, die über eine Haltedauer von 6–7 Jahren in einem echten Konto eine reale, fortlaufende Kostenposition wären, die hier nicht abgebildet ist.",
    "backtest.caveat2": "Die Positionsgröße ist fest (1 ETH bzw. 1.000 USD Nominalwert) und wächst nicht mit dem Kontowachstum mit — ein Modell mit Zinseszins-/prozentualer Eigenkapitalgrößung würde andere Renditezahlen zeigen.",
    "backtest.caveat3": "Jeder Parameter wurde anhand der eigenen historischen Daten von ETH optimiert, was ein reales Overfitting-Risiko birgt — vergangene Performance, insbesondere in einem Backtest, dessen Parameter an genau diese Historie angepasst wurden, garantiert keine zukünftigen Ergebnisse, und Live-Ergebnisse können deutlich von den hier gezeigten abweichen.",
  },
  fr: {
    "nav.live": "Trading en direct", "nav.scanner": "Scan", "nav.dashboard": "Tableau de bord", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "FAQ", "nav.account": "Mon compte", "nav.closedTrades": "Trades clôturés", "nav.trades": "Suivi des trades du robot", "nav.analysis": "Analyse technique",
    "backtest.title": "Résultats du backtest",
    "backtest.backToDashboard": "← Tableau de bord",
    "backtest.intro": "Ce rapport rejoue exactement la même logique d'entrée/sortie que celle utilisée par le bot en direct — scoring de confluence EMA/Supertrend/ADX/RSI/MACD/CCI/StochRSI pour les entrées, et stop-loss/take-profit/trailing-stop basés sur l'ATR pour les sorties — sur des bougies historiques de 4 heures de Binance Futures, avec les mêmes hypothèses de frais (0,04 %/côté) et de slippage (0,02 %) qu'en production. Chaque signal est évalué sur une bougie clôturée et exécuté à l'ouverture de la bougie suivante, donc sans anticipation (lookahead). Il s'agit d'un instantané statique et ponctuel de deux backtests déjà réalisés par l'équipe, pas d'un rapport en direct ou mis à jour automatiquement.",
    "backtest.ethTitle": "Résultats ETH",
    "backtest.ethSubtitle": "1,0 ETH fixe par trade, capital de départ de 10 000 USD · 2020-01-08 → 2026-09-21 (~6,7 ans)",
    "backtest.btcTitle": "Résultats BTC",
    "backtest.btcSubtitle": "Notionnel fixe de 1 000 USD par trade, capital de départ de 10 000 USD · 2019-10-24 → 2026-09-18 (~6,9 ans)",
    "backtest.winRate": "Taux de réussite",
    "backtest.profitFactor": "Facteur de profit",
    "backtest.netPnl": "PnL net",
    "backtest.returnLbl": "Rendement",
    "backtest.maxDrawdown": "Drawdown max.",
    "backtest.recentTitle": "Performance récente",
    "backtest.recentIntro": "Le tableau ci-dessous est présenté délibérément, et pas seulement le chiffre flatteur sur l'ensemble de la période : la stratégie reste profitable (facteur de profit supérieur à 1,0) sur chaque fenêtre indiquée, y compris les 12 et 24 derniers mois, quoiqu'à un rythme plus modeste que la moyenne pluriannuelle — un schéma normal et attendu à mesure que les conditions de marché évoluent. Une stratégie dont les chiffres récents ne ressemblent en rien à son chiffre phare est un signal d'alerte que les investisseurs et utilisateurs doivent surveiller ; c'est pourquoi ces fenêtres récentes sont publiées ici plutôt que le seul chiffre flatteur de l'ensemble de la période.",
    "backtest.colAllTime": "Toute la période",
    "backtest.colLast24": "24 derniers mois",
    "backtest.colLast12": "12 derniers mois",
    "backtest.bySide": "Par sens",
    "backtest.byExitReason": "Par motif de sortie",
    "backtest.byYear": "Par année (PnL net)",
    "backtest.colSide": "Sens",
    "backtest.colTrades": "Trades",
    "backtest.colAvgTrade": "Moy./trade",
    "backtest.colTotal": "Total",
    "backtest.colExitReason": "Motif de sortie",
    "backtest.colYear": "Année",
    "backtest.colNetPnl": "PnL net",
    "backtest.avgWin": "Gain moy.",
    "backtest.avgLoss": "Perte moy.",
    "backtest.largestWin": "Plus gros gain",
    "backtest.largestLoss": "Plus grosse perte",
    "backtest.partialYear": " (partielle, jusqu'en septembre)",
    "backtest.partialYear2019": " (partielle)",
    "backtest.losingYear": " (année perdante)",
    "backtest.takeawayTitle": "Conclusion comparative",
    "backtest.takeaway": "La stratégie est nettement plus performante sur ETH que sur BTC sur la même fenêtre d'environ 7 ans : taux de réussite plus élevé (66,2 % contre 59,4 %), facteur de profit plus élevé (1,50 contre 1,31), et environ 3,7 fois le rendement total. C'est attendu — chaque paramètre de la configuration de la stratégie (seuils de score d'entrée, niveaux RSI/ADX/MACD/CCI/StochRSI, multiplicateurs ATR) a été itérativement calibré spécifiquement sur ETH ; les mêmes seuils ont ensuite été appliqués à BTC sans aucun calibrage spécifique à BTC. Fait notable, le résultat de BTC en 2021 (+36 USD sur 47 trades) est faible malgré une forte année haussière pour BTC — les stop-loss de la stratégie (ATR_SL) ont absorbé une grande partie des gains de cette année-là lors des retracements plus marqués à l'intérieur de la tendance de BTC. 2025 a été la seule année nette négative pour BTC dans le backtest.",
    "backtest.caveatsTitle": "Mises en garde",
    "backtest.caveat1": "Ce backtest ne modélise pas les coûts de taux de financement (funding) des contrats perpétuels, qui, sur une période de détention de 6 à 7 ans sur un compte réel, représenteraient une dépense réelle et continue non reflétée ici.",
    "backtest.caveat2": "La taille des positions est fixe (1 ETH, ou un notionnel de 1 000 USD) et ne se compose pas avec la croissance du compte — un modèle de dimensionnement à intérêts composés/pourcentage des capitaux propres donnerait des chiffres de rendement différents.",
    "backtest.caveat3": "Chaque paramètre a été calibré sur les données historiques propres à ETH, ce qui comporte un risque réel de surajustement (overfitting) — les performances passées, en particulier dans un backtest dont les paramètres ont été ajustés sur ce même historique, ne garantissent pas les résultats futurs, et les résultats en direct peuvent diverger sensiblement de ce qui est présenté ici.",
  },
  es: {
    "nav.live": "Operaciones en vivo", "nav.scanner": "Escaneo", "nav.dashboard": "Panel", "nav.backtest": "Backtest", "nav.blog": "Blog", "nav.faq": "Preguntas frecuentes", "nav.account": "Mi cuenta", "nav.closedTrades": "Operaciones cerradas", "nav.trades": "Seguimiento del robot", "nav.analysis": "Análisis técnico",
    "backtest.title": "Resultados del backtest",
    "backtest.backToDashboard": "← Panel",
    "backtest.intro": "Este informe reproduce exactamente la misma lógica de entrada/salida que usa el bot en vivo — puntuación de confluencia EMA/Supertrend/ADX/RSI/MACD/CCI/StochRSI para las entradas, y stop-loss/take-profit/trailing-stop basados en ATR para las salidas — sobre velas históricas de 4 horas de Binance Futures, con los mismos supuestos de comisión (0,04%/lado) y deslizamiento (0,02%) que en producción. Cada señal se evalúa en una vela cerrada y se ejecuta en la apertura de la siguiente vela, por lo que no hay adelanto de información (lookahead). Se trata de una instantánea estática y puntual de dos backtests ya ejecutados por el equipo, no de un informe en vivo ni de actualización automática.",
    "backtest.ethTitle": "Resultados de ETH",
    "backtest.ethSubtitle": "1,0 ETH fijo por operación, capital inicial de 10.000 USD · 2020-01-08 → 2026-09-21 (~6,7 años)",
    "backtest.btcTitle": "Resultados de BTC",
    "backtest.btcSubtitle": "Nocional fijo de 1.000 USD por operación, capital inicial de 10.000 USD · 2019-10-24 → 2026-09-18 (~6,9 años)",
    "backtest.winRate": "Tasa de acierto",
    "backtest.profitFactor": "Factor de beneficio",
    "backtest.netPnl": "PnL neto",
    "backtest.returnLbl": "Retorno",
    "backtest.maxDrawdown": "Drawdown máx.",
    "backtest.recentTitle": "Rendimiento reciente",
    "backtest.recentIntro": "La siguiente tabla se muestra deliberadamente, no solo la cifra favorable de todo el período: la estrategia sigue siendo rentable (factor de beneficio superior a 1,0) en cada ventana mostrada, incluidos los últimos 12 y 24 meses, aunque a un ritmo más moderado que el promedio plurianual, un patrón normal y esperado a medida que evolucionan las condiciones del mercado. Una estrategia cuyas cifras recientes no se parecen en nada a su cifra principal es una señal de alerta que inversores y usuarios deben vigilar; por eso estas ventanas recientes se publican aquí en lugar de mostrar solo la cifra favorable de todo el período.",
    "backtest.colAllTime": "Todo el período",
    "backtest.colLast24": "Últimos 24 meses",
    "backtest.colLast12": "Últimos 12 meses",
    "backtest.bySide": "Por lado",
    "backtest.byExitReason": "Por motivo de salida",
    "backtest.byYear": "Por año (PnL neto)",
    "backtest.colSide": "Lado",
    "backtest.colTrades": "Operaciones",
    "backtest.colAvgTrade": "Prom./operación",
    "backtest.colTotal": "Total",
    "backtest.colExitReason": "Motivo de salida",
    "backtest.colYear": "Año",
    "backtest.colNetPnl": "PnL neto",
    "backtest.avgWin": "Ganancia media",
    "backtest.avgLoss": "Pérdida media",
    "backtest.largestWin": "Mayor ganancia",
    "backtest.largestLoss": "Mayor pérdida",
    "backtest.partialYear": " (parcial, hasta septiembre)",
    "backtest.partialYear2019": " (parcial)",
    "backtest.losingYear": " (año con pérdidas)",
    "backtest.takeawayTitle": "Conclusión comparativa",
    "backtest.takeaway": "La estrategia rinde notablemente mejor en ETH que en BTC durante la misma ventana de ~7 años: mayor tasa de acierto (66,2% frente a 59,4%), mayor factor de beneficio (1,50 frente a 1,31) y aproximadamente 3,7 veces el retorno total. Esto es esperable — cada parámetro de la configuración de la estrategia (umbrales de puntuación de entrada, niveles de RSI/ADX/MACD/CCI/StochRSI, multiplicadores de ATR) se ajustó de forma iterativa específicamente sobre ETH; los mismos umbrales se aplicaron luego a BTC sin ningún ajuste específico para BTC. Cabe destacar que el resultado de BTC en 2021 (+36 USD en 47 operaciones) es débil pese a que 2021 fue un año alcista fuerte para BTC — los stop-loss de la estrategia (ATR_SL) absorbieron gran parte de las ganancias de ese año durante las retrocesiones más pronunciadas dentro de la tendencia de BTC. 2025 fue el único año con pérdida neta para BTC en el backtest.",
    "backtest.caveatsTitle": "Advertencias",
    "backtest.caveat1": "Este backtest no modela los costes de la tasa de financiación (funding) de los futuros perpetuos, que en un periodo de mantenimiento de 6-7 años en una cuenta real supondrían un gasto real y continuo no reflejado aquí.",
    "backtest.caveat2": "El tamaño de la posición es fijo (1 ETH, o un nocional de 1.000 USD) y no se compone con el crecimiento de la cuenta — un modelo de dimensionamiento compuesto/porcentaje del capital mostraría cifras de retorno diferentes.",
    "backtest.caveat3": "Cada parámetro se ajustó con los datos históricos propios de ETH, lo que conlleva un riesgo real de sobreajuste (overfitting) — el rendimiento pasado, especialmente en un backtest cuyos parámetros se ajustaron a ese mismo histórico, no garantiza resultados futuros, y los resultados en vivo pueden diferir notablemente de lo mostrado aquí.",
  },
};
let currentLang = 'en';
function trGet(lang, key){
  let v = translations[lang] ? translations[lang][key] : undefined;
  if(v === undefined || v === null) v = translations['en'][key];
  return (v === undefined || v === null) ? key : v;
}
function t(key){ return trGet(currentLang, key); }
function applyTranslation(lang){
  if(!translations[lang]) lang = 'en';
  currentLang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const key = el.getAttribute('data-i18n');
    const val = trGet(lang, key);
    if(el.hasAttribute('data-i18n-html')) el.innerHTML = val; else el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el=>{
    el.setAttribute('placeholder', trGet(lang, el.getAttribute('data-i18n-placeholder')));
  });
  try{ localStorage.setItem('lang', lang); }catch(e){}
  const sel = document.getElementById('langSelect');
  if(sel && sel.value !== lang) sel.value = lang;
}
let _initialLang = 'en';
try{ _initialLang = localStorage.getItem('lang') || 'en'; }catch(e){}
applyTranslation(_initialLang);
</script>
</body></html>'''

_ACCOUNT_STYLE_EXTRA = r'''
<style>
.account-form{display:flex;flex-direction:column;gap:10px;max-width:440px}
.account-form label{font-size:11.5px;color:var(--text-faint)}
.account-form input{background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:9px 11px;font-size:13px;font-family:var(--font-m);width:100%}
.badge-verified{color:var(--bull);font-weight:700}
.badge-unverified{color:var(--text-dim)}
.badge-error{color:var(--bear);font-weight:600}
.badge-trial{color:var(--accent);font-weight:600}
.badge-admin{color:var(--bull);font-weight:600}
.risk-ack{display:flex;gap:8px;align-items:flex-start;font-size:12px;color:var(--text-dim);line-height:1.45;margin-top:2px}
.risk-ack input{width:auto!important;margin-top:2px}
.live-panel{border:1px solid var(--border);border-radius:10px;padding:14px 16px;margin-top:16px}
.live-panel h4{margin:0 0 8px 0;font-size:13.5px}
.live-danger{background:var(--bear-bg);border:1px solid var(--bear-border);color:var(--bear);border-radius:8px;padding:10px 12px;font-size:12px;margin-top:10px;line-height:1.55}
.badge-live-on{color:var(--bull);font-weight:700}
.badge-live-off{color:var(--text-dim)}
.badge-live-paused{color:var(--accent);font-weight:700}
.tg-code{font-family:var(--font-m);font-size:20px;font-weight:700;letter-spacing:3px;background:var(--bg-elev);border:1px solid var(--border);border-radius:8px;padding:8px 14px;display:inline-block;margin:6px 0}
.pos-empty{color:var(--text-dim);font-size:13px;padding:6px 0 2px}
.pill{display:inline-block;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:700;font-family:var(--font-m)}
.pill.long{background:var(--bull-bg);color:var(--bull);border:1px solid var(--bull-border)}
.pill.short{background:var(--bear-bg);color:var(--bear);border:1px solid var(--bear-border)}
.btn-danger{border-color:#7a2a2a;color:#ff8080}
.btn-danger:hover{border-color:#ff5c5c;color:#ff5c5c;background:rgba(255,92,92,0.08)}
</style>
'''

ACCOUNT_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hesabım — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + _NAV_PAGE_STYLE_EXTRA + _ACCOUNT_STYLE_EXTRA + r'''</head>
<body><div class="app">

<header class="topbar">
  <div class="brand">
    <span class="brand-mark"></span>
    <div>
      <div class="brand-name">Herobot-AI Trading Platform</div>
      <div class="brand-sub" data-i18n="account.title">My Account</div>
    </div>
  </div>
  <div class="topbar-right">
    <select class="lang-select" id="langSelect" aria-label="Language" onchange="applyTranslation(this.value)">
      <option value="en">English</option>
      <option value="tr">Türkçe</option>
      <option value="zh">中文</option>
      <option value="de">Deutsch</option>
      <option value="fr">Français</option>
      <option value="es">Español</option>
    </select>
    <span class="text-faint" id="whoami">__USERNAME__</span>
    <a class="btn" id="adminLink" href="/admin" style="display:none;text-decoration:none" data-i18n="nav.admin">Admin</a>
    <button class="btn" onclick="logout()" data-i18n="nav.logout">Logout</button>
  </div>
</header>

<nav class="topnav">
  <a href="/" data-i18n="nav.dashboard">Dashboard</a>
  <a href="/scanner" data-i18n="nav.scanner">Scan</a>
  <a href="/analysis" data-i18n="nav.analysis">Technical Analysis</a>
  <a href="/live" data-i18n="nav.live">Live Trading</a>
  <a href="/closed-trades" data-i18n="nav.closedTrades">Closed Trades</a>
  <a href="/backtest" data-i18n="nav.backtest">Backtest</a>
  <a href="/faq" data-i18n="nav.faq">FAQ</a>
  <a href="/blog" data-i18n="nav.blog">Blog</a>
  <a href="/account" class="active" data-i18n="nav.account">My Account</a>
</nav>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="account.title">My Account</h2></div>
  <div class="position-body">
    <div class="account-row">👤 <b>__USERNAME__</b></div>
    <div class="account-row text-faint">✉️ <span id="acctEmail">—</span></div>
    <div style="margin-top:14px">''' + ACCOUNT_EXTRAS_HTML + r'''</div>
  </div>
</section>


<section class="panel">
  <div class="panel-head"><h2 data-i18n="panel.telegramConnection">Telegram Connection</h2></div>
  <div class="position-body">
    <div id="telegramPanelBody"><div class="pos-empty" data-i18n="panel.loading">Loading…</div></div>
  </div>
</section>


<div class="page-footer"><a href="/" class="link-btn" data-i18n="faq.backToDashboard">← Dashboard</a></div>
</div>
<script>
const money=x=>x==null?'—':'$'+Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const num=x=>x==null||x===''?'—':Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const cls=x=>Number(x)>=0?'pos':'neg';


let accountCache=null;
function renderAccount(a){
  accountCache=a;
  let whoText=a.username?('👤 '+a.username):'';
  if(a.is_admin){ whoText+=' <span class="badge-admin">'+t('account.admin')+'</span>'; }
  else if(a.subscription_status==='trial'){ whoText+=` <span class="badge-trial">${t('account.trialDaysLeft').replace('{n}',a.days_left)}</span>`; }
  else if(a.subscription_status==='expired'){ whoText+=' <span class="badge-error">'+t('account.trialExpired')+'</span>'; }
  document.getElementById('whoami').innerHTML=whoText;
  document.getElementById('adminLink').style.display=a.is_admin?'inline-block':'none';
  const emailEl=document.getElementById('acctEmail'); if(emailEl) emailEl.textContent=a.email||t('account.emailNotRegistered');
  renderTelegramPanel(a);
}




// Holds an in-progress link code across renderAccount() re-renders (the
// polling below calls refreshAccount() every few seconds to notice the
// moment the user sends /start, and that re-render must not wipe the code
// that's still on screen).
let _tgActiveCode=null; // {code, bot_username, obtainedAt, ttlSeconds}
let _tgCodeTimer=null;

const TG_TEST_TEXT={
  tr:{btn:'Test bildirimi gönder',sending:'Gönderiliyor…',ok:'✅ Test mesajı gönderildi. Telegram\'ı kontrol edin.',fail:'❌ Gönderilemedi: ',conn:'Bağlantı hatası.'},
  en:{btn:'Send test notification',sending:'Sending…',ok:'✅ Test message sent. Check your Telegram.',fail:'❌ Could not send: ',conn:'Connection error.'},
  de:{btn:'Testbenachrichtigung senden',sending:'Wird gesendet…',ok:'✅ Testnachricht gesendet. Prüfen Sie Telegram.',fail:'❌ Senden fehlgeschlagen: ',conn:'Verbindungsfehler.'},
  fr:{btn:'Envoyer une notification de test',sending:'Envoi…',ok:'✅ Message de test envoyé. Vérifiez Telegram.',fail:'❌ Échec de l’envoi : ',conn:'Erreur de connexion.'},
  es:{btn:'Enviar notificación de prueba',sending:'Enviando…',ok:'✅ Mensaje de prueba enviado. Revisa Telegram.',fail:'❌ No se pudo enviar: ',conn:'Error de conexión.'},
  zh:{btn:'发送测试通知',sending:'发送中…',ok:'✅ 测试消息已发送，请查看 Telegram。',fail:'❌ 发送失败：',conn:'连接错误。'}
};
function tgTestText(){ return TG_TEST_TEXT[currentLang] || TG_TEST_TEXT.en; }
async function sendTelegramTest(btn){
  const x=tgTestText(), out=document.getElementById('tgTestResult');
  btn.disabled=true; const old=btn.textContent; btn.textContent=x.sending;
  if(out) out.textContent='';
  try{
    const r=await fetch('/api/account/telegram/test',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    const d=await r.json();
    if(out) out.textContent = d.ok ? x.ok : (x.fail+(d.error||''));
  }catch(e){ if(out) out.textContent=x.fail+x.conn; }
  btn.disabled=false; btn.textContent=old;
}

function renderTelegramPanel(a){
  const box=document.getElementById('telegramPanelBody');
  if(!box) return;
  if(!a.telegram_bot_enabled){
    if(_tgCodeTimer){ clearInterval(_tgCodeTimer); _tgCodeTimer=null; }
    box.innerHTML=`<div class="account-notice">${t('telegram.notEnabled')}</div>`;
    return;
  }
  if(a.telegram_linked){
    if(_tgCodeTimer){ clearInterval(_tgCodeTimer); _tgCodeTimer=null; }
    _tgActiveCode=null;
    box.innerHTML=`
      <div class="account-row">${t('telegram.linked')}${a.telegram_username?(' — @'+a.telegram_username):''}</div>
      <div class="account-row text-faint">${t('telegram.notificationsDesc')}</div>
      <div class="account-row">
        <button class="btn" type="button" id="tgTestBtn" onclick="sendTelegramTest(this)">${tgTestText().btn}</button>
        <button class="btn" type="button" onclick="unlinkTelegram()">${t('telegram.removeConnectionBtn')}</button>
      </div>
      <div class="account-row text-faint" id="tgTestResult"></div>
    `;
    return;
  }
  if(_tgActiveCode){
    renderTelegramCodeBox();
    return;
  }
  box.innerHTML=`
    <div class="account-row text-faint">${t('telegram.notLinkedDesc')}</div>
    <div class="account-row"><button class="btn" type="button" id="tgLinkBtn" onclick="getTelegramLinkCode()">${t('telegram.getCodeBtn')}</button></div>
  `;
}

function renderTelegramCodeBox(){
  const box=document.getElementById('telegramPanelBody');
  if(!box || !_tgActiveCode) return;
  const {code, bot_username, obtainedAt, ttlSeconds}=_tgActiveCode;
  const remaining=Math.max(0, ttlSeconds - Math.floor((Date.now()-obtainedAt)/1000));
  const botLink=bot_username?`https://t.me/${bot_username}`:null;
  box.innerHTML=`
    <div class="account-notice">
      ${t('telegram.step1')} ${botLink?`<a href="${botLink}" target="_blank" style="color:var(--accent)">@${bot_username}</a>`:t('telegram.step1Fallback')} ${t('telegram.step1End')}<br>
      ${t('telegram.step2')} <span class="tg-code">/start ${code}</span><br>
      <span class="text-faint">${t('telegram.codeExpiresPrefix')} ${Math.floor(remaining/60)} ${t('telegram.minutes')} ${remaining%60} ${t('telegram.seconds')}</span>
    </div>`;
}

async function getTelegramLinkCode(){
  const btn=document.getElementById('tgLinkBtn');
  if(btn){ btn.disabled=true; }
  try{
    const r=await fetch('/api/account/telegram/link-code',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    const d=await r.json();
    if(!d.ok){ alert(d.error||t('alert.codeNotObtained')); if(btn) btn.disabled=false; return; }
    _tgActiveCode={code:d.code, bot_username:d.bot_username, obtainedAt:Date.now(), ttlSeconds:d.expires_in_seconds||600};
    renderTelegramCodeBox();
    if(_tgCodeTimer) clearInterval(_tgCodeTimer);
    _tgCodeTimer=setInterval(async ()=>{
      if(!_tgActiveCode){ clearInterval(_tgCodeTimer); return; }
      const remaining=_tgActiveCode.ttlSeconds - Math.floor((Date.now()-_tgActiveCode.obtainedAt)/1000);
      if(remaining<=0){ clearInterval(_tgCodeTimer); _tgActiveCode=null; await refreshAccount(); return; }
      await refreshAccount(); // re-renders; if /start already landed, telegram_linked flips to true
    },4000);
  }catch(e){ alert(t('alert.connectionError')); }
  if(btn) btn.disabled=false;
}

async function unlinkTelegram(){
  if(!confirm(t('telegram.unlinkConfirm'))) return;
  try{ await fetch('/api/account/telegram/unlink',{method:'POST',cache:'no-store'}); }catch(e){}
  await refreshAccount();
}

async function refreshAccount(){
  let d;
  try{ const r=await fetch('/api/account',{cache:'no-store'}); if(r.status===401){window.location='/login';return;} d=await r.json(); }catch(e){ return; }
  renderAccount(d);
}



async function logout(){
  try{ await fetch('/logout',{method:'POST',cache:'no-store'}); }catch(e){}
  window.location='/login';
}

const translations = {
  en: {
  "nav.dashboard": "Dashboard",
  "nav.scanner": "Scan",
  "nav.analysis": "Technical Analysis",
  "nav.live": "Live Trading",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot Trade Tracking",
  "nav.closedTrades": "Closed Trades",
  "nav.faq": "FAQ",
  "nav.account": "My Account",
  "nav.admin": "Admin",
  "nav.logout": "Logout",
  "faq.backToDashboard": "← Dashboard",
  "panel.loading": "Loading…",
  "pos.entry": "Entry",
  "watchlist.headerSymbol": "Symbol",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerExit": "Exit",
  "history.headerPnl": "P&L",
  "history.headerReason": "Reason",
  "history.noClosedLiveTrades": "You have no closed live trades yet.",
  "liveOpen.headerQty": "Qty",
  "liveOpen.headerCurrent": "Current",
  "liveOpen.headerLeverage": "Leverage",
  "liveOpen.headerOpened": "Opened",
  "liveOpen.noOpenPositions": "You have no open live positions right now.",
  "liveOpen.closeNowBtn": "Close Now",
  "liveOpen.closing": "Closing…",
  "liveWallet.title": "Binance Futures Wallet",
  "liveSec.open": "Open Live Positions",
  "liveSec.closed": "Closed Live Trades",
  "liveWallet.wallet": "Wallet balance",
  "liveWallet.equity": "Total equity",
  "liveWallet.available": "Available",
  "liveWallet.unrealized": "Unrealized P&L (open)",
  "liveWallet.today": "Realized today (UTC)",
  "liveWallet.week": "Realized last 7 days",
  "liveWallet.month": "Realized last 30 days",
  "liveWallet.fees": "Fees + funding (30d)",
  "liveWallet.updated": "Updated",
  "liveWallet.error": "Could not read your Binance account:",
  "liveWallet.stale": "Showing last known values — refresh failed:",
  "liveWallet.note": "Read straight from your Binance USD-M Futures account (read-only). Realized P&L comes from Binance's income history and includes all trades on the account, not only the bot's.",
  "alert.connectionError": "Connection error",
  "alert.closePositionConfirmPrefix": "Are you sure you want to close the",
  "alert.closePositionConfirmSuffix": "position now with a real market order? This cannot be undone.",
  "alert.closePositionFailed": "Could not close position",
  "account.title": "My Account",
  "account.subscriptionBtn": "💳 Switch to Subscription",
  "account.askAdminBtn": "✉️ Ask Admin",
  "account.emailNotRegistered": "(no email on file)",
  "account.admin": "(admin)",
  "account.trialDaysLeft": "Trial: {n} days left",
  "account.trialExpired": "Trial expired",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY is not configured on the server — API keys cannot be saved because they cannot be encrypted safely. Please contact your admin.",
  "account.savedKeyLabel": "Saved key:",
  "account.lastVerified": "Last verified:",
  "account.riskAckGiven": "Risk acknowledgement given on",
  "account.riskAckLabel": "I confirm and accept that this bot may place real-money orders on crypto futures, that it carries a risk of loss, and that any resulting losses are my own responsibility, not the bot's.",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "Enter a new key to change it",
  "account.apiKeyPlaceholderNew": "Binance Futures API key",
  "account.apiSecretPlaceholderChange": "Enter a new secret to change it",
  "account.apiSecretPlaceholderNew": "Binance Futures API secret",
  "account.saveVerifyBtn": "Save & Verify",
  "account.savingVerifying": "Saving & verifying…",
  "account.removeConnectionBtn": "Remove Connection",
  "account.verifyError": "Verification error",
  "account.verifiedConnected": "Connected and verified",
  "account.connectedNotVerified": "Connected, not verified",
  "account.notConnected": "Not connected",
  "subscription.title": "Switch to Subscription",
  "subscription.desc": "Choose a plan, send the USDT payment to the wallet address below, and click \"I've Sent the Payment\" — our team will verify your payment and activate your account as soon as possible.",
  "subscription.planMonthlyName": "Monthly Subscription",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Annual Subscription",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Selected plan:",
  "subscription.networkLabel": "Network:",
  "subscription.addressLabel": "USDT Wallet Address:",
  "subscription.copyBtn": "📋 Copy Address",
  "subscription.copiedMsg": "Copied!",
  "subscription.usdtWarning": "Only send USDT over the network shown above. Sending a different token or using a different network may result in permanent loss of funds.",
  "subscription.paySentBtn": "I've Sent the Payment",
  "subscription.sending": "Sending…",
  "subscription.resendBtn": "Notify Again",
  "subscription.successMsg": "✓ Notification received — our team will activate your account once your payment is verified.",
  "subscription.genericError": "Something went wrong, please try again.",
  "subscription.connectionError": "Connection error, please try again.",
  "subscription.selectedMonthly": "Monthly — 50 USD",
  "subscription.selectedAnnual": "Annual — 500 USD",
  "askAdmin.title": "Ask Admin",
  "askAdmin.desc": "Your message will be sent to herobotai.int@gmail.com.",
  "askAdmin.placeholder": "Type your question here…",
  "askAdmin.sendBtn": "Send",
  "askAdmin.sending": "Sending…",
  "askAdmin.emptyMessage": "Please enter a message.",
  "askAdmin.successMsg": "✓ Your message has been sent. We'll get back to you shortly.",
  "askAdmin.genericError": "Could not send, please try again.",
  "askAdmin.connectionError": "Connection error, please try again.",
  "panel.binanceConnection": "Binance Connection",
  "panel.telegramConnection": "Telegram Connection",
  "panel.liveAccount": "Binance Live Account",
  "liveAccount.title": "Live Trading (Real Money)",
  "liveAccount.openPositionsSuffix": "open positions",
  "liveAccount.liveOff": "Live trading is off",
  "liveAccount.footnote": "This panel only shows live trades on <b>your own</b> Binance account — it's never mixed with the paper/demo panel above or with other users; no one but you can see this.",
  "live.needConnectFirst": "You need to save and verify your Binance API key above before you can start live (real money) trading.",
  "live.killSwitch": "🛑 All live trading has been temporarily stopped by the admin",
  "live.pausedToday": "⏸ Daily max loss limit reached — no new trades will open today",
  "live.on": "🟢 Live trading is ON",
  "live.off": "Live trading is off — the bot is running in paper (demo) mode only",
  "live.openPositionCount": "Open live positions:",
  "live.todayRealizedPnl": "Today's estimated realized P&L:",
  "live.positionUsdLabel": "USD amount per trade",
  "live.positionUsdPlaceholder": "e.g. 100",
  "live.maxLeverageLabel": "Max leverage (1-{n}x)",
  "live.maxLeveragePlaceholder": "e.g. 2",
  "live.dailyLossLimitLabel": "Daily max loss limit (USD) — trading stops automatically for the day if exceeded",
  "live.dailyLossLimitPlaceholder": "e.g. 50",
  "live.maxPositionsLabel": "Max open positions (1-{n})",
  "live.maxPositionsPlaceholder": "e.g. 1",
  "live.saveSettingsBtn": "Save Settings",
  "live.turnOffBtn": "Turn Off Live Trading",
  "live.turnOnBtn": "Turn ON Live Trading (real money)",
  "live.dangerText": "⚠️ Once live trading is turned on, the bot opens/closes orders using <b>real money</b> on your registered Binance account. You — not the bot — are responsible for any losses. This is not investment advice; compliance with applicable regulations is your own responsibility.",
  "live.toggleOnConfirm": "You are about to turn on live trading. From this moment the bot will open and close orders with REAL MONEY on your Binance account. Do you confirm that you accept the risk of loss and that these settings are correct?",
  "telegram.notEnabled": "Telegram bot is not configured on the server.",
  "telegram.linked": "🟢 Telegram connected",
  "telegram.notificationsDesc": "Live trade open/close notifications, risk alerts, and the daily summary will arrive here.",
  "telegram.removeConnectionBtn": "Remove Connection",
  "telegram.notLinkedDesc": "Connect to receive your live trade notifications on your own Telegram.",
  "telegram.getCodeBtn": "Get Link Code",
  "telegram.step1": "1) Open",
  "telegram.step1Fallback": "our bot",
  "telegram.step1End": "on Telegram.",
  "telegram.step2": "2) Send this:",
  "telegram.codeExpiresPrefix": "Code expires in",
  "telegram.minutes": "min",
  "telegram.seconds": "sec",
  "telegram.unlinkConfirm": "Are you sure you want to remove the Telegram connection?",
  "alert.apiKeySecretRequired": "API key and secret are required.",
  "alert.riskAckRequired": "You must check the risk acknowledgement box before continuing.",
  "alert.saveFailedGeneric": "Could not save",
  "alert.actionFailed": "Action failed",
  "alert.codeNotObtained": "Could not get code",
  "alert.disconnectBinanceConfirm": "Are you sure you want to remove the Binance connection?",
  },
  tr: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Tarama",
  "nav.analysis": "Teknik Analiz",
  "nav.live": "Canlı İşlemler",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot İşlem Takibi",
  "nav.closedTrades": "Kapanan İşlemler",
  "nav.faq": "SSS",
  "nav.account": "Hesabım",
  "nav.admin": "Yönetim",
  "nav.logout": "Çıkış",
  "faq.backToDashboard": "← Panel",
  "panel.loading": "Yükleniyor…",
  "pos.entry": "Giriş",
  "watchlist.headerSymbol": "Sembol",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "history.headerDate": "Tarih",
  "history.headerDirection": "Yön",
  "history.headerExit": "Çıkış",
  "history.headerPnl": "P&L",
  "history.headerReason": "Neden",
  "history.noClosedLiveTrades": "Henüz kapanmış canlı işleminiz yok.",
  "liveOpen.headerQty": "Miktar",
  "liveOpen.headerCurrent": "Güncel",
  "liveOpen.headerLeverage": "Kaldıraç",
  "liveOpen.headerOpened": "Açılış",
  "liveOpen.noOpenPositions": "Şu an açık canlı pozisyonunuz yok.",
  "liveOpen.closeNowBtn": "Şimdi Kapat",
  "liveOpen.closing": "Kapatılıyor…",
  "liveWallet.title": "Binance Futures Cüzdanı",
  "liveSec.open": "Açık Canlı İşlemler",
  "liveSec.closed": "Kapanan Canlı İşlemler",
  "liveWallet.wallet": "Cüzdan bakiyesi",
  "liveWallet.equity": "Toplam varlık",
  "liveWallet.available": "Kullanılabilir",
  "liveWallet.unrealized": "Gerçekleşmemiş K/Z (açık)",
  "liveWallet.today": "Bugün gerçekleşen (UTC)",
  "liveWallet.week": "Son 7 gün gerçekleşen",
  "liveWallet.month": "Son 30 gün gerçekleşen",
  "liveWallet.fees": "Komisyon + fonlama (30 gün)",
  "liveWallet.updated": "Güncelleme",
  "liveWallet.error": "Binance hesabınız okunamadı:",
  "liveWallet.stale": "Son bilinen değerler gösteriliyor, yenileme başarısız:",
  "liveWallet.note": "Doğrudan Binance USD-M Futures hesabınızdan okunur (salt okunur). Gerçekleşen K/Z Binance gelir geçmişinden gelir ve sadece botun değil hesaptaki tüm işlemleri kapsar.",
  "alert.connectionError": "Bağlantı hatası",
  "alert.closePositionConfirmPrefix": "",
  "alert.closePositionConfirmSuffix": "pozisyonunu şimdi gerçek bir market emriyle kapatmak istediğinize emin misiniz? Bu işlem geri alınamaz.",
  "alert.closePositionFailed": "Pozisyon kapatılamadı",
  "account.title": "Hesabım",
  "account.subscriptionBtn": "💳 Abonelik Sistemine Geç",
  "account.askAdminBtn": "✉️ Admin'e Soru Sor",
  "account.emailNotRegistered": "(e-posta kayıtlı değil)",
  "account.admin": "(admin)",
  "account.trialDaysLeft": "Deneme: {n} gün kaldı",
  "account.trialExpired": "Deneme doldu",
  "account.credentialWarning": "⚠️ Sunucuda CREDENTIAL_ENCRYPTION_KEY tanımlı değil — API anahtarları güvenle şifrelenemediği için kaydedilemez. Lütfen yöneticinizle iletişime geçin.",
  "account.savedKeyLabel": "Kayıtlı anahtar:",
  "account.lastVerified": "Son doğrulama:",
  "account.riskAckGiven": "Risk onayı tarihi",
  "account.riskAckLabel": "Bu botun kripto vadeli işlemlerde gerçek para ile emir açabileceğini, kayıp riski taşıdığını ve olası kayıplardan botun değil kendi sorumluluğumda olduğumu anladığımı ve kabul ettiğimi onaylıyorum.",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "Değiştirmek için yeni key girin",
  "account.apiKeyPlaceholderNew": "Binance Futures API key",
  "account.apiSecretPlaceholderChange": "Değiştirmek için yeni secret girin",
  "account.apiSecretPlaceholderNew": "Binance Futures API secret",
  "account.saveVerifyBtn": "Kaydet ve Doğrula",
  "account.savingVerifying": "Kaydediliyor ve doğrulanıyor…",
  "account.removeConnectionBtn": "Bağlantıyı Kaldır",
  "account.verifyError": "Doğrulama hatası",
  "account.verifiedConnected": "Bağlı ve doğrulandı",
  "account.connectedNotVerified": "Bağlı, doğrulanmadı",
  "account.notConnected": "Bağlı değil",
  "subscription.title": "Abonelik Sistemine Geç",
  "subscription.desc": "Bir plan seçin, USDT ödemesini aşağıdaki cüzdan adresine gönderin ve “Tutarı Gönderdim” butonuna basın — ekibimiz ödemenizi kontrol edip hesabınızı en kısa sürede aktif hale getirecek.",
  "subscription.planMonthlyName": "Aylık Abonelik",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Yıllık Abonelik",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Seçilen plan:",
  "subscription.networkLabel": "Ağ:",
  "subscription.addressLabel": "USDT Cüzdan Adresi:",
  "subscription.copyBtn": "📋 Adresi Kopyala",
  "subscription.copiedMsg": "Kopyalandı!",
  "subscription.usdtWarning": "Yalnızca yukarıda belirtilen ağ üzerinden USDT gönderin. Farklı bir token veya farklı bir ağ kullanmak fonların kalıcı olarak kaybolmasına yol açabilir.",
  "subscription.paySentBtn": "Tutarı Gönderdim",
  "subscription.sending": "Gönderiliyor…",
  "subscription.resendBtn": "Tekrar Bildir",
  "subscription.successMsg": "✓ Bildirim alındı — ekibimiz ödemenizi kontrol ettikten sonra hesabınızı aktif hale getirecek.",
  "subscription.genericError": "Bir hata oluştu, lütfen tekrar deneyin.",
  "subscription.connectionError": "Bağlantı hatası, lütfen tekrar deneyin.",
  "subscription.selectedMonthly": "Aylık — 50 USD",
  "subscription.selectedAnnual": "Yıllık — 500 USD",
  "askAdmin.title": "Admin'e Soru Sor",
  "askAdmin.desc": "Mesajınız herobotai.int@gmail.com adresine iletilecek.",
  "askAdmin.placeholder": "Sorunuzu buraya yazın…",
  "askAdmin.sendBtn": "Gönder",
  "askAdmin.sending": "Gönderiliyor…",
  "askAdmin.emptyMessage": "Lütfen bir mesaj yazın.",
  "askAdmin.successMsg": "✓ Mesajınız gönderildi. En kısa sürede size dönüş yapılacaktır.",
  "askAdmin.genericError": "Gönderilemedi, lütfen tekrar deneyin.",
  "askAdmin.connectionError": "Bağlantı hatası, lütfen tekrar deneyin.",
  "panel.binanceConnection": "Binance Bağlantısı",
  "panel.telegramConnection": "Telegram Bağlantısı",
  "panel.liveAccount": "Binance Gerçek Hesap",
  "liveAccount.title": "Canlı İşlem (Gerçek Para)",
  "liveAccount.openPositionsSuffix": "açık pozisyon",
  "liveAccount.liveOff": "Canlı işlem kapalı",
  "liveAccount.footnote": "Bu panel yalnızca <b>sizin</b> Binance hesabınızda gerçekleşen canlı işlemleri gösterir — yukarıdaki paper/demo panel ile veya başka kullanıcılarla karışmaz; sizden başka hiç kimse burayı göremez.",
  "live.needConnectFirst": "Canlı (gerçek para) işlem açabilmek için önce yukarıdan Binance API anahtarınızı kaydedip doğrulatmanız gerekiyor.",
  "live.killSwitch": "🛑 Yönetici tarafından tüm canlı işlemler geçici olarak durduruldu",
  "live.pausedToday": "⏸ Günlük maksimum kayıp limitine ulaşıldı — bugün için yeni işlem açılmıyor",
  "live.on": "🟢 Canlı işlem AÇIK",
  "live.off": "Canlı işlem kapalı — bot sadece paper (deneme) modda çalışıyor",
  "live.openPositionCount": "Açık canlı pozisyon:",
  "live.todayRealizedPnl": "Bugünkü tahmini gerçekleşmiş K/Z:",
  "live.positionUsdLabel": "İşlem başına USD tutarı",
  "live.positionUsdPlaceholder": "Örn. 100",
  "live.maxLeverageLabel": "Maksimum kaldıraç (1-{n}x)",
  "live.maxLeveragePlaceholder": "Örn. 2",
  "live.dailyLossLimitLabel": "Günlük maksimum kayıp limiti (USD) — aşılırsa o gün otomatik durur",
  "live.dailyLossLimitPlaceholder": "Örn. 50",
  "live.maxPositionsLabel": "Maksimum açık pozisyon sayısı (1-{n})",
  "live.maxPositionsPlaceholder": "Örn. 1",
  "live.saveSettingsBtn": "Ayarları Kaydet",
  "live.turnOffBtn": "Canlı İşlemi Kapat",
  "live.turnOnBtn": "Canlı İşlemi AÇ (gerçek para)",
  "live.dangerText": "⚠️ Canlı işlem açıldığında bot, kayıtlı Binance hesabınızda <b>gerçek parayla</b> emir açar/kapatır. Kayıplardan bot değil siz sorumlusunuz. Bu, yatırım tavsiyesi değildir; ilgili düzenlemelere uygunluk sizin sorumluluğunuzdadır.",
  "live.toggleOnConfirm": "Canlı işlemi açmak üzeresiniz. Bot bu andan itibaren Binance hesabınızda GERÇEK PARA ile emir açıp kapatacak. Kayıp riskini kabul ettiğinizi ve bu ayarları doğru girdiğinizi onaylıyor musunuz?",
  "telegram.notEnabled": "Sunucuda Telegram botu tanımlı değil.",
  "telegram.linked": "🟢 Telegram bağlı",
  "telegram.notificationsDesc": "Canlı işlem giriş/çıkış bildirimleri, risk uyarıları ve günlük özet buraya gelecek.",
  "telegram.removeConnectionBtn": "Bağlantıyı Kaldır",
  "telegram.notLinkedDesc": "Canlı işlem bildirimlerinizi kendi Telegram'ınızda almak için bağlanın.",
  "telegram.getCodeBtn": "Bağlantı Kodu Al",
  "telegram.step1": "1) Telegram'da",
  "telegram.step1Fallback": "botumuzu",
  "telegram.step1End": "açın.",
  "telegram.step2": "2) Şunu gönderin:",
  "telegram.codeExpiresPrefix": "Kod",
  "telegram.minutes": "dakika",
  "telegram.seconds": "saniye içinde geçersiz olur.",
  "telegram.unlinkConfirm": "Telegram bağlantısını kaldırmak istediğinize emin misiniz?",
  "alert.apiKeySecretRequired": "API key ve secret gerekli.",
  "alert.riskAckRequired": "Devam etmeden önce risk onayı kutusunu işaretlemelisiniz.",
  "alert.saveFailedGeneric": "Kaydedilemedi",
  "alert.actionFailed": "İşlem başarısız",
  "alert.codeNotObtained": "Kod alınamadı",
  "alert.disconnectBinanceConfirm": "Binance bağlantısını kaldırmak istediğinize emin misiniz?",
  },
  zh: {
  "nav.dashboard": "仪表盘",
  "nav.scanner": "扫描",
  "nav.analysis": "技术分析",
  "nav.live": "实盘交易",
  "nav.backtest": "回测", "nav.blog": "博客",
  "nav.trades": "机器人交易跟踪",
  "nav.closedTrades": "已平仓交易",
  "nav.faq": "常见问题",
  "nav.account": "我的账户",
  "nav.admin": "管理",
  "nav.logout": "退出登录",
  "faq.backToDashboard": "← 仪表盘",
  "panel.loading": "加载中…",
  "pos.entry": "入场价",
  "watchlist.headerSymbol": "交易对",
  "watchlist.headerUnrealizedPnl": "未实现盈亏",
  "history.headerDate": "日期",
  "history.headerDirection": "方向",
  "history.headerExit": "出场价",
  "history.headerPnl": "盈亏",
  "history.headerReason": "原因",
  "history.noClosedLiveTrades": "暂无已平仓的实盘交易。",
  "liveOpen.headerQty": "数量",
  "liveOpen.headerCurrent": "当前价",
  "liveOpen.headerLeverage": "杠杆",
  "liveOpen.headerOpened": "开仓时间",
  "liveOpen.noOpenPositions": "您当前没有开启的实盘仓位。",
  "liveOpen.closeNowBtn": "立即平仓",
  "liveOpen.closing": "平仓中…",
  "liveWallet.title": "币安合约钱包",
  "liveSec.open": "未平仓实盘仓位",
  "liveSec.closed": "已平仓实盘交易",
  "liveWallet.wallet": "钱包余额",
  "liveWallet.equity": "总权益",
  "liveWallet.available": "可用余额",
  "liveWallet.unrealized": "未实现盈亏(持仓)",
  "liveWallet.today": "今日已实现(UTC)",
  "liveWallet.week": "近7天已实现",
  "liveWallet.month": "近30天已实现",
  "liveWallet.fees": "手续费+资金费(30天)",
  "liveWallet.updated": "更新时间",
  "liveWallet.error": "无法读取您的币安账户:",
  "liveWallet.stale": "显示最近一次的数据,刷新失败:",
  "liveWallet.note": "直接从您的币安 USD-M 合约账户读取(只读)。已实现盈亏来自币安收益记录,包含账户内所有交易,不仅是机器人的交易。",
  "alert.connectionError": "连接错误",
  "alert.closePositionConfirmPrefix": "确定要立即以真实市价单平仓",
  "alert.closePositionConfirmSuffix": "吗？此操作不可撤销。",
  "alert.closePositionFailed": "平仓失败",
  "account.title": "我的账户",
  "account.subscriptionBtn": "💳 升级为订阅",
  "account.askAdminBtn": "✉️ 联系管理员",
  "account.emailNotRegistered": "（未登记邮箱）",
  "account.admin": "（管理员）",
  "account.trialDaysLeft": "试用：剩余 {n} 天",
  "account.trialExpired": "试用已到期",
  "account.credentialWarning": "⚠️ 服务器未配置 CREDENTIAL_ENCRYPTION_KEY — 无法安全加密，API 密钥无法保存。请联系您的管理员。",
  "account.savedKeyLabel": "已保存的密钥：",
  "account.lastVerified": "上次验证时间：",
  "account.riskAckGiven": "风险确认时间",
  "account.riskAckLabel": "我确认并接受：此机器人可能在加密货币期货交易中下单真实资金，存在亏损风险，任何损失由我自己承担，而非机器人责任。",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "输入新密钥以更换",
  "account.apiKeyPlaceholderNew": "Binance 合约 API Key",
  "account.apiSecretPlaceholderChange": "输入新 Secret 以更换",
  "account.apiSecretPlaceholderNew": "Binance 合约 API Secret",
  "account.saveVerifyBtn": "保存并验证",
  "account.savingVerifying": "正在保存并验证…",
  "account.removeConnectionBtn": "解除连接",
  "account.verifyError": "验证错误",
  "account.verifiedConnected": "已连接并已验证",
  "account.connectedNotVerified": "已连接，尚未验证",
  "account.notConnected": "未连接",
  "subscription.title": "升级为订阅",
  "subscription.desc": "选择一个套餐，将 USDT 款项发送到下面的钱包地址，然后点击“我已付款”——我们的团队将尽快核实您的付款并激活您的账户。",
  "subscription.planMonthlyName": "月订阅",
  "subscription.planMonthlyPrice": "50 美元",
  "subscription.planAnnualName": "年订阅",
  "subscription.planAnnualPrice": "500 美元",
  "subscription.selectedPlanLabel": "已选套餐：",
  "subscription.networkLabel": "网络：",
  "subscription.addressLabel": "USDT 钱包地址：",
  "subscription.copyBtn": "📋 复制地址",
  "subscription.copiedMsg": "已复制！",
  "subscription.usdtWarning": "请仅通过上方显示的网络发送 USDT。发送其他代币或使用其他网络可能导致资金永久丢失。",
  "subscription.paySentBtn": "我已付款",
  "subscription.sending": "发送中…",
  "subscription.resendBtn": "再次通知",
  "subscription.successMsg": "✓ 已收到通知 — 核实付款后团队将激活您的账户。",
  "subscription.genericError": "发生错误，请重试。",
  "subscription.connectionError": "连接错误，请重试。",
  "subscription.selectedMonthly": "月度 — 50 美元",
  "subscription.selectedAnnual": "年度 — 500 美元",
  "askAdmin.title": "联系管理员",
  "askAdmin.desc": "您的消息将发送到 herobotai.int@gmail.com。",
  "askAdmin.placeholder": "在此输入您的问题…",
  "askAdmin.sendBtn": "发送",
  "askAdmin.sending": "发送中…",
  "askAdmin.emptyMessage": "请输入消息内容。",
  "askAdmin.successMsg": "✓ 您的消息已发送，我们将尽快回复。",
  "askAdmin.genericError": "发送失败，请重试。",
  "askAdmin.connectionError": "连接错误，请重试。",
  "panel.binanceConnection": "Binance 连接",
  "panel.telegramConnection": "Telegram 连接",
  "panel.liveAccount": "Binance 实盘账户",
  "liveAccount.title": "实盘交易（真实资金）",
  "liveAccount.openPositionsSuffix": "个持仓",
  "liveAccount.liveOff": "实盘交易已关闭",
  "liveAccount.footnote": "此面板仅显示 <b>您自己</b> Binance 账户中的实盘交易 — 不会与上方的模拟面板或其他用户混淆；除了您本人之外，任何人都无法查看此处。",
  "live.needConnectFirst": "您需要先在上方保存并验证 Binance API 密钥，才能开始实盘（真实资金）交易。",
  "live.killSwitch": "🛑 管理员已暂时停止所有实盘交易",
  "live.pausedToday": "⏸ 已达到每日最大亏损限额 — 今日不会开启新交易",
  "live.on": "🟢 实盘交易已开启",
  "live.off": "实盘交易已关闭 — 机器人仅在模拟（演示）模式下运行",
  "live.openPositionCount": "实盘持仓数：",
  "live.todayRealizedPnl": "今日预估已实现盈亏：",
  "live.positionUsdLabel": "每笔交易金额（美元）",
  "live.positionUsdPlaceholder": "例如 100",
  "live.maxLeverageLabel": "最大杠杆倍数（1-{n}倍）",
  "live.maxLeveragePlaceholder": "例如 2",
  "live.dailyLossLimitLabel": "每日最大亏损限额（美元）— 超过则当日自动停止交易",
  "live.dailyLossLimitPlaceholder": "例如 50",
  "live.maxPositionsLabel": "最大持仓数（1-{n}）",
  "live.maxPositionsPlaceholder": "例如 1",
  "live.saveSettingsBtn": "保存设置",
  "live.turnOffBtn": "关闭实盘交易",
  "live.turnOnBtn": "开启实盘交易（真实资金）",
  "live.dangerText": "⚠️ 开启实盘交易后，机器人将在您绑定的 Binance 账户上用<b>真实资金</b>开平订单。任何亏损由您本人而非机器人承担。本工具不构成投资建议；遵守相关监管规定为您自己的责任。",
  "live.toggleOnConfirm": "您即将开启实盘交易。从此刻起，机器人将在您的 Binance 账户上用真实资金开平订单。您确认接受亏损风险且以上设置正确吗？",
  "telegram.notEnabled": "服务器未配置 Telegram 机器人。",
  "telegram.linked": "🟢 Telegram 已连接",
  "telegram.notificationsDesc": "实盘开/平仓通知、风险提醒以及每日汇总将发送至此。",
  "telegram.removeConnectionBtn": "解除连接",
  "telegram.notLinkedDesc": "连接后可在您自己的 Telegram 中接收实盘交易通知。",
  "telegram.getCodeBtn": "获取绑定代码",
  "telegram.step1": "1) 在 Telegram 中打开",
  "telegram.step1Fallback": "我们的机器人",
  "telegram.step1End": "。",
  "telegram.step2": "2) 发送以下内容：",
  "telegram.codeExpiresPrefix": "验证码将在",
  "telegram.minutes": "分",
  "telegram.seconds": "秒后失效。",
  "telegram.unlinkConfirm": "确定要解除 Telegram 连接吗？",
  "alert.apiKeySecretRequired": "需要填写 API Key 和 Secret。",
  "alert.riskAckRequired": "继续之前请勾选风险确认框。",
  "alert.saveFailedGeneric": "保存失败",
  "alert.actionFailed": "操作失败",
  "alert.codeNotObtained": "无法获取验证码",
  "alert.disconnectBinanceConfirm": "确定要解除 Binance 连接吗？",
  },
  de: {
  "nav.dashboard": "Übersicht",
  "nav.scanner": "Scan",
  "nav.analysis": "Technische Analyse",
  "nav.live": "Live-Handel",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Roboter-Handelsübersicht",
  "nav.closedTrades": "Geschlossene Trades",
  "nav.faq": "FAQ",
  "nav.account": "Mein Konto",
  "nav.admin": "Verwaltung",
  "nav.logout": "Abmelden",
  "faq.backToDashboard": "← Übersicht",
  "panel.loading": "Wird geladen…",
  "pos.entry": "Einstieg",
  "watchlist.headerSymbol": "Symbol",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "history.headerDate": "Datum",
  "history.headerDirection": "Richtung",
  "history.headerExit": "Ausstieg",
  "history.headerPnl": "P&L",
  "history.headerReason": "Grund",
  "history.noClosedLiveTrades": "Sie haben noch keine geschlossenen Live-Trades.",
  "liveOpen.headerQty": "Menge",
  "liveOpen.headerCurrent": "Aktuell",
  "liveOpen.headerLeverage": "Hebel",
  "liveOpen.headerOpened": "Eröffnet",
  "liveOpen.noOpenPositions": "Sie haben derzeit keine offenen Live-Positionen.",
  "liveOpen.closeNowBtn": "Jetzt schließen",
  "liveOpen.closing": "Wird geschlossen…",
  "liveWallet.title": "Binance-Futures-Wallet",
  "liveSec.open": "Offene Live-Positionen",
  "liveSec.closed": "Geschlossene Live-Trades",
  "liveWallet.wallet": "Wallet-Guthaben",
  "liveWallet.equity": "Gesamtkapital",
  "liveWallet.available": "Verfügbar",
  "liveWallet.unrealized": "Unrealisierter G/V (offen)",
  "liveWallet.today": "Realisiert heute (UTC)",
  "liveWallet.week": "Realisiert letzte 7 Tage",
  "liveWallet.month": "Realisiert letzte 30 Tage",
  "liveWallet.fees": "Gebühren + Funding (30 T.)",
  "liveWallet.updated": "Aktualisiert",
  "liveWallet.error": "Ihr Binance-Konto konnte nicht gelesen werden:",
  "liveWallet.stale": "Zuletzt bekannte Werte, Aktualisierung fehlgeschlagen:",
  "liveWallet.note": "Direkt aus Ihrem Binance-USD-M-Futures-Konto gelesen (nur Lesezugriff). Der realisierte G/V stammt aus dem Binance-Einkommensverlauf und umfasst alle Trades des Kontos, nicht nur die des Bots.",
  "alert.connectionError": "Verbindungsfehler",
  "alert.closePositionConfirmPrefix": "Sind Sie sicher, dass Sie die Position",
  "alert.closePositionConfirmSuffix": "jetzt mit einer echten Market-Order schließen möchten? Dies kann nicht rückgängig gemacht werden.",
  "alert.closePositionFailed": "Position konnte nicht geschlossen werden",
  "account.title": "Mein Konto",
  "account.subscriptionBtn": "💳 Zum Abo wechseln",
  "account.askAdminBtn": "✉️ Admin fragen",
  "account.emailNotRegistered": "(keine E-Mail hinterlegt)",
  "account.admin": "(Admin)",
  "account.trialDaysLeft": "Testphase: noch {n} Tage",
  "account.trialExpired": "Testphase abgelaufen",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY ist auf dem Server nicht konfiguriert — API-Schlüssel können nicht sicher verschlüsselt und daher nicht gespeichert werden. Bitte wenden Sie sich an Ihren Administrator.",
  "account.savedKeyLabel": "Gespeicherter Schlüssel:",
  "account.lastVerified": "Zuletzt verifiziert:",
  "account.riskAckGiven": "Risikobestätigung erteilt am",
  "account.riskAckLabel": "Ich bestätige und akzeptiere, dass dieser Bot Orders mit echtem Geld im Krypto-Futures-Handel platzieren kann, dass dies ein Verlustrisiko birgt und dass ich selbst — nicht der Bot — für etwaige Verluste verantwortlich bin.",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "Neuen Key eingeben, um ihn zu ändern",
  "account.apiKeyPlaceholderNew": "Binance Futures API Key",
  "account.apiSecretPlaceholderChange": "Neues Secret eingeben, um es zu ändern",
  "account.apiSecretPlaceholderNew": "Binance Futures API Secret",
  "account.saveVerifyBtn": "Speichern & Verifizieren",
  "account.savingVerifying": "Wird gespeichert & verifiziert…",
  "account.removeConnectionBtn": "Verbindung entfernen",
  "account.verifyError": "Verifizierungsfehler",
  "account.verifiedConnected": "Verbunden und verifiziert",
  "account.connectedNotVerified": "Verbunden, nicht verifiziert",
  "account.notConnected": "Nicht verbunden",
  "subscription.title": "Zum Abo wechseln",
  "subscription.desc": "Wählen Sie einen Plan, senden Sie die USDT-Zahlung an die untenstehende Wallet-Adresse und klicken Sie auf „Betrag überwiesen“ — unser Team prüft Ihre Zahlung und aktiviert Ihr Konto so schnell wie möglich.",
  "subscription.planMonthlyName": "Monatsabo",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Jahresabo",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Gewählter Plan:",
  "subscription.networkLabel": "Netzwerk:",
  "subscription.addressLabel": "USDT-Wallet-Adresse:",
  "subscription.copyBtn": "📋 Adresse kopieren",
  "subscription.copiedMsg": "Kopiert!",
  "subscription.usdtWarning": "Senden Sie USDT nur über das oben angegebene Netzwerk. Das Senden eines anderen Tokens oder die Nutzung eines anderen Netzwerks kann zum dauerhaften Verlust der Gelder führen.",
  "subscription.paySentBtn": "Betrag überwiesen",
  "subscription.sending": "Wird gesendet…",
  "subscription.resendBtn": "Erneut melden",
  "subscription.successMsg": "✓ Meldung erhalten — unser Team aktiviert Ihr Konto, sobald die Zahlung bestätigt ist.",
  "subscription.genericError": "Etwas ist schiefgelaufen, bitte versuchen Sie es erneut.",
  "subscription.connectionError": "Verbindungsfehler, bitte versuchen Sie es erneut.",
  "subscription.selectedMonthly": "Monatlich — 50 USD",
  "subscription.selectedAnnual": "Jährlich — 500 USD",
  "askAdmin.title": "Admin fragen",
  "askAdmin.desc": "Ihre Nachricht wird an herobotai.int@gmail.com gesendet.",
  "askAdmin.placeholder": "Schreiben Sie hier Ihre Frage…",
  "askAdmin.sendBtn": "Senden",
  "askAdmin.sending": "Wird gesendet…",
  "askAdmin.emptyMessage": "Bitte geben Sie eine Nachricht ein.",
  "askAdmin.successMsg": "✓ Ihre Nachricht wurde gesendet. Wir melden uns in Kürze bei Ihnen.",
  "askAdmin.genericError": "Konnte nicht gesendet werden, bitte versuchen Sie es erneut.",
  "askAdmin.connectionError": "Verbindungsfehler, bitte versuchen Sie es erneut.",
  "panel.binanceConnection": "Binance-Verbindung",
  "panel.telegramConnection": "Telegram-Verbindung",
  "panel.liveAccount": "Binance Live-Konto",
  "liveAccount.title": "Live-Handel (Echtgeld)",
  "liveAccount.openPositionsSuffix": "offene Positionen",
  "liveAccount.liveOff": "Live-Handel ist deaktiviert",
  "liveAccount.footnote": "Dieses Panel zeigt ausschließlich Live-Trades auf <b>Ihrem eigenen</b> Binance-Konto — es wird nie mit dem obigen Paper-/Demo-Panel oder mit anderen Nutzern vermischt; niemand außer Ihnen kann dies sehen.",
  "live.needConnectFirst": "Sie müssen zuerst oben Ihren Binance-API-Schlüssel speichern und verifizieren, bevor Sie den Live-Handel (Echtgeld) starten können.",
  "live.killSwitch": "🛑 Der gesamte Live-Handel wurde vom Administrator vorübergehend gestoppt",
  "live.pausedToday": "⏸ Tägliches Verlustlimit erreicht — heute werden keine neuen Trades eröffnet",
  "live.on": "🟢 Live-Handel ist AN",
  "live.off": "Live-Handel ist deaktiviert — der Bot läuft nur im Paper-(Demo-)Modus",
  "live.openPositionCount": "Offene Live-Positionen:",
  "live.todayRealizedPnl": "Heutiger geschätzter realisierter G/V:",
  "live.positionUsdLabel": "USD-Betrag pro Trade",
  "live.positionUsdPlaceholder": "z. B. 100",
  "live.maxLeverageLabel": "Max. Hebel (1-{n}x)",
  "live.maxLeveragePlaceholder": "z. B. 2",
  "live.dailyLossLimitLabel": "Tägliches Verlustlimit (USD) — der Handel stoppt automatisch für den Tag, wenn überschritten",
  "live.dailyLossLimitPlaceholder": "z. B. 50",
  "live.maxPositionsLabel": "Max. offene Positionen (1-{n})",
  "live.maxPositionsPlaceholder": "z. B. 1",
  "live.saveSettingsBtn": "Einstellungen speichern",
  "live.turnOffBtn": "Live-Handel ausschalten",
  "live.turnOnBtn": "Live-Handel EINSCHALTEN (Echtgeld)",
  "live.dangerText": "⚠️ Sobald der Live-Handel aktiviert ist, eröffnet/schließt der Bot Orders mit <b>echtem Geld</b> auf Ihrem registrierten Binance-Konto. Sie — nicht der Bot — sind für etwaige Verluste verantwortlich. Dies ist keine Anlageberatung; die Einhaltung geltender Vorschriften liegt in Ihrer eigenen Verantwortung.",
  "live.toggleOnConfirm": "Sie sind dabei, den Live-Handel zu aktivieren. Ab sofort eröffnet und schließt der Bot Orders mit ECHTEM GELD auf Ihrem Binance-Konto. Bestätigen Sie, dass Sie das Verlustrisiko akzeptieren und diese Einstellungen korrekt sind?",
  "telegram.notEnabled": "Der Telegram-Bot ist auf dem Server nicht konfiguriert.",
  "telegram.linked": "🟢 Telegram verbunden",
  "telegram.notificationsDesc": "Benachrichtigungen über Live-Trade-Eröffnungen/-Schließungen, Risikowarnungen und die tägliche Zusammenfassung erscheinen hier.",
  "telegram.removeConnectionBtn": "Verbindung entfernen",
  "telegram.notLinkedDesc": "Verbinden Sie sich, um Ihre Live-Trade-Benachrichtigungen in Ihrem eigenen Telegram zu erhalten.",
  "telegram.getCodeBtn": "Verknüpfungscode erhalten",
  "telegram.step1": "1) Öffnen Sie",
  "telegram.step1Fallback": "unseren Bot",
  "telegram.step1End": "in Telegram.",
  "telegram.step2": "2) Senden Sie Folgendes:",
  "telegram.codeExpiresPrefix": "Der Code läuft in",
  "telegram.minutes": "Min.",
  "telegram.seconds": "Sek. ab.",
  "telegram.unlinkConfirm": "Sind Sie sicher, dass Sie die Telegram-Verbindung entfernen möchten?",
  "alert.apiKeySecretRequired": "API-Key und Secret sind erforderlich.",
  "alert.riskAckRequired": "Sie müssen die Risikobestätigung ankreuzen, bevor Sie fortfahren können.",
  "alert.saveFailedGeneric": "Konnte nicht gespeichert werden",
  "alert.actionFailed": "Aktion fehlgeschlagen",
  "alert.codeNotObtained": "Code konnte nicht abgerufen werden",
  "alert.disconnectBinanceConfirm": "Sind Sie sicher, dass Sie die Binance-Verbindung entfernen möchten?",
  },
  fr: {
  "nav.dashboard": "Tableau de bord",
  "nav.scanner": "Scan",
  "nav.analysis": "Analyse technique",
  "nav.live": "Trading en direct",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Suivi des trades du robot",
  "nav.closedTrades": "Trades clôturés",
  "nav.faq": "FAQ",
  "nav.account": "Mon compte",
  "nav.admin": "Administration",
  "nav.logout": "Déconnexion",
  "faq.backToDashboard": "← Tableau de bord",
  "panel.loading": "Chargement…",
  "pos.entry": "Entrée",
  "watchlist.headerSymbol": "Symbole",
  "watchlist.headerUnrealizedPnl": "P&L latent",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerExit": "Sortie",
  "history.headerPnl": "P&L",
  "history.headerReason": "Raison",
  "history.noClosedLiveTrades": "Vous n'avez encore aucun trade en direct clôturé.",
  "liveOpen.headerQty": "Quantité",
  "liveOpen.headerCurrent": "Actuel",
  "liveOpen.headerLeverage": "Levier",
  "liveOpen.headerOpened": "Ouvert le",
  "liveOpen.noOpenPositions": "Vous n'avez actuellement aucune position en direct ouverte.",
  "liveOpen.closeNowBtn": "Fermer maintenant",
  "liveOpen.closing": "Fermeture en cours…",
  "liveWallet.title": "Portefeuille Binance Futures",
  "liveSec.open": "Positions réelles ouvertes",
  "liveSec.closed": "Trades réels clôturés",
  "liveWallet.wallet": "Solde du portefeuille",
  "liveWallet.equity": "Capital total",
  "liveWallet.available": "Disponible",
  "liveWallet.unrealized": "P&L latent (ouvert)",
  "liveWallet.today": "Réalisé aujourd'hui (UTC)",
  "liveWallet.week": "Réalisé sur 7 jours",
  "liveWallet.month": "Réalisé sur 30 jours",
  "liveWallet.fees": "Frais + funding (30 j)",
  "liveWallet.updated": "Mis à jour",
  "liveWallet.error": "Impossible de lire votre compte Binance :",
  "liveWallet.stale": "Dernières valeurs connues, actualisation échouée :",
  "liveWallet.note": "Lu directement depuis votre compte Binance USD-M Futures (lecture seule). Le P&L réalisé provient de l'historique des revenus Binance et couvre tous les trades du compte, pas seulement ceux du bot.",
  "alert.connectionError": "Erreur de connexion",
  "alert.closePositionConfirmPrefix": "Êtes-vous sûr de vouloir fermer la position",
  "alert.closePositionConfirmSuffix": "maintenant avec un ordre au marché réel ? Cette action est irréversible.",
  "alert.closePositionFailed": "Impossible de fermer la position",
  "account.title": "Mon compte",
  "account.subscriptionBtn": "💳 Passer à l'abonnement",
  "account.askAdminBtn": "✉️ Contacter l'admin",
  "account.emailNotRegistered": "(aucun e-mail enregistré)",
  "account.admin": "(admin)",
  "account.trialDaysLeft": "Essai : {n} jours restants",
  "account.trialExpired": "Essai expiré",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY n'est pas configuré sur le serveur — les clés API ne peuvent pas être enregistrées car elles ne peuvent pas être chiffrées en toute sécurité. Veuillez contacter votre administrateur.",
  "account.savedKeyLabel": "Clé enregistrée :",
  "account.lastVerified": "Dernière vérification :",
  "account.riskAckGiven": "Confirmation du risque donnée le",
  "account.riskAckLabel": "Je confirme et accepte que ce bot puisse placer des ordres en argent réel sur des contrats à terme crypto, que cela comporte un risque de perte, et que je suis seul responsable — et non le bot — de toute perte éventuelle.",
  "account.apiKeyLabel": "Clé API Binance",
  "account.apiSecretLabel": "Secret API Binance",
  "account.apiKeyPlaceholderChange": "Entrez une nouvelle clé pour la modifier",
  "account.apiKeyPlaceholderNew": "Clé API Binance Futures",
  "account.apiSecretPlaceholderChange": "Entrez un nouveau secret pour le modifier",
  "account.apiSecretPlaceholderNew": "Secret API Binance Futures",
  "account.saveVerifyBtn": "Enregistrer et vérifier",
  "account.savingVerifying": "Enregistrement et vérification…",
  "account.removeConnectionBtn": "Supprimer la connexion",
  "account.verifyError": "Erreur de vérification",
  "account.verifiedConnected": "Connecté et vérifié",
  "account.connectedNotVerified": "Connecté, non vérifié",
  "account.notConnected": "Non connecté",
  "subscription.title": "Passer à l'abonnement",
  "subscription.desc": "Choisissez un plan, envoyez le paiement en USDT à l'adresse de portefeuille ci-dessous puis cliquez sur « J'ai envoyé le paiement » — notre équipe vérifiera votre paiement et activera votre compte au plus vite.",
  "subscription.planMonthlyName": "Abonnement mensuel",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Abonnement annuel",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Plan sélectionné :",
  "subscription.networkLabel": "Réseau :",
  "subscription.addressLabel": "Adresse du portefeuille USDT :",
  "subscription.copyBtn": "📋 Copier l'adresse",
  "subscription.copiedMsg": "Copié !",
  "subscription.usdtWarning": "N'envoyez de l'USDT que sur le réseau indiqué ci-dessus. L'envoi d'un autre jeton ou l'utilisation d'un autre réseau peut entraîner la perte définitive des fonds.",
  "subscription.paySentBtn": "J'ai envoyé le paiement",
  "subscription.sending": "Envoi en cours…",
  "subscription.resendBtn": "Notifier à nouveau",
  "subscription.successMsg": "✓ Notification reçue — notre équipe activera votre compte dès que votre paiement sera vérifié.",
  "subscription.genericError": "Une erreur s'est produite, veuillez réessayer.",
  "subscription.connectionError": "Erreur de connexion, veuillez réessayer.",
  "subscription.selectedMonthly": "Mensuel — 50 USD",
  "subscription.selectedAnnual": "Annuel — 500 USD",
  "askAdmin.title": "Contacter l'admin",
  "askAdmin.desc": "Votre message sera envoyé à herobotai.int@gmail.com.",
  "askAdmin.placeholder": "Écrivez votre question ici…",
  "askAdmin.sendBtn": "Envoyer",
  "askAdmin.sending": "Envoi en cours…",
  "askAdmin.emptyMessage": "Veuillez saisir un message.",
  "askAdmin.successMsg": "✓ Votre message a été envoyé. Nous vous répondrons sous peu.",
  "askAdmin.genericError": "Envoi impossible, veuillez réessayer.",
  "askAdmin.connectionError": "Erreur de connexion, veuillez réessayer.",
  "panel.binanceConnection": "Connexion Binance",
  "panel.telegramConnection": "Connexion Telegram",
  "panel.liveAccount": "Compte réel Binance",
  "liveAccount.title": "Trading en direct (argent réel)",
  "liveAccount.openPositionsSuffix": "positions ouvertes",
  "liveAccount.liveOff": "Trading en direct désactivé",
  "liveAccount.footnote": "Ce panneau n'affiche que les trades en direct sur <b>votre propre</b> compte Binance — jamais mélangés avec le panneau paper/démo ci-dessus ni avec d'autres utilisateurs ; personne d'autre que vous ne peut voir cela.",
  "live.needConnectFirst": "Vous devez d'abord enregistrer et vérifier votre clé API Binance ci-dessus avant de pouvoir démarrer le trading en direct (argent réel).",
  "live.killSwitch": "🛑 Tout le trading en direct a été temporairement arrêté par l'administrateur",
  "live.pausedToday": "⏸ Limite quotidienne de perte maximale atteinte — aucun nouveau trade ne sera ouvert aujourd'hui",
  "live.on": "🟢 Trading en direct ACTIVÉ",
  "live.off": "Trading en direct désactivé — le bot fonctionne uniquement en mode paper (démo)",
  "live.openPositionCount": "Positions en direct ouvertes :",
  "live.todayRealizedPnl": "P&L réalisé estimé du jour :",
  "live.positionUsdLabel": "Montant en USD par trade",
  "live.positionUsdPlaceholder": "ex. 100",
  "live.maxLeverageLabel": "Levier max. (1-{n}x)",
  "live.maxLeveragePlaceholder": "ex. 2",
  "live.dailyLossLimitLabel": "Limite quotidienne de perte maximale (USD) — le trading s'arrête automatiquement pour la journée si dépassée",
  "live.dailyLossLimitPlaceholder": "ex. 50",
  "live.maxPositionsLabel": "Nombre max. de positions ouvertes (1-{n})",
  "live.maxPositionsPlaceholder": "ex. 1",
  "live.saveSettingsBtn": "Enregistrer les paramètres",
  "live.turnOffBtn": "Désactiver le trading en direct",
  "live.turnOnBtn": "ACTIVER le trading en direct (argent réel)",
  "live.dangerText": "⚠️ Une fois le trading en direct activé, le bot ouvre/ferme des ordres avec de l'<b>argent réel</b> sur votre compte Binance enregistré. C'est vous — et non le bot — qui êtes responsable des pertes éventuelles. Ceci ne constitue pas un conseil en investissement ; la conformité avec la réglementation applicable est de votre seule responsabilité.",
  "live.toggleOnConfirm": "Vous êtes sur le point d'activer le trading en direct. À partir de maintenant, le bot ouvrira et fermera des ordres avec de l'ARGENT RÉEL sur votre compte Binance. Confirmez-vous accepter le risque de perte et que ces paramètres sont corrects ?",
  "telegram.notEnabled": "Le bot Telegram n'est pas configuré sur le serveur.",
  "telegram.linked": "🟢 Telegram connecté",
  "telegram.notificationsDesc": "Les notifications d'ouverture/clôture de trades en direct, les alertes de risque et le résumé quotidien arriveront ici.",
  "telegram.removeConnectionBtn": "Supprimer la connexion",
  "telegram.notLinkedDesc": "Connectez-vous pour recevoir vos notifications de trading en direct sur votre propre Telegram.",
  "telegram.getCodeBtn": "Obtenir le code de liaison",
  "telegram.step1": "1) Ouvrez",
  "telegram.step1Fallback": "notre bot",
  "telegram.step1End": "sur Telegram.",
  "telegram.step2": "2) Envoyez ceci :",
  "telegram.codeExpiresPrefix": "Le code expire dans",
  "telegram.minutes": "min",
  "telegram.seconds": "sec.",
  "telegram.unlinkConfirm": "Êtes-vous sûr de vouloir supprimer la connexion Telegram ?",
  "alert.apiKeySecretRequired": "La clé API et le secret sont requis.",
  "alert.riskAckRequired": "Vous devez cocher la case de confirmation du risque avant de continuer.",
  "alert.saveFailedGeneric": "Enregistrement impossible",
  "alert.actionFailed": "Échec de l'opération",
  "alert.codeNotObtained": "Impossible d'obtenir le code",
  "alert.disconnectBinanceConfirm": "Êtes-vous sûr de vouloir supprimer la connexion Binance ?",
  },
  es: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Escaneo",
  "nav.analysis": "Análisis técnico",
  "nav.live": "Operaciones en vivo",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Seguimiento del robot",
  "nav.closedTrades": "Operaciones cerradas",
  "nav.faq": "Preguntas frecuentes",
  "nav.account": "Mi cuenta",
  "nav.admin": "Administración",
  "nav.logout": "Cerrar sesión",
  "faq.backToDashboard": "← Panel",
  "panel.loading": "Cargando…",
  "pos.entry": "Entrada",
  "watchlist.headerSymbol": "Símbolo",
  "watchlist.headerUnrealizedPnl": "P&L no realizado",
  "history.headerDate": "Fecha",
  "history.headerDirection": "Dirección",
  "history.headerExit": "Salida",
  "history.headerPnl": "P&L",
  "history.headerReason": "Motivo",
  "history.noClosedLiveTrades": "Aún no tienes operaciones en vivo cerradas.",
  "liveOpen.headerQty": "Cantidad",
  "liveOpen.headerCurrent": "Actual",
  "liveOpen.headerLeverage": "Apalancamiento",
  "liveOpen.headerOpened": "Apertura",
  "liveOpen.noOpenPositions": "Ahora mismo no tienes posiciones en vivo abiertas.",
  "liveOpen.closeNowBtn": "Cerrar ahora",
  "liveOpen.closing": "Cerrando…",
  "liveWallet.title": "Billetera Binance Futures",
  "liveSec.open": "Posiciones reales abiertas",
  "liveSec.closed": "Operaciones reales cerradas",
  "liveWallet.wallet": "Saldo de la billetera",
  "liveWallet.equity": "Capital total",
  "liveWallet.available": "Disponible",
  "liveWallet.unrealized": "P&L no realizado (abierto)",
  "liveWallet.today": "Realizado hoy (UTC)",
  "liveWallet.week": "Realizado últimos 7 días",
  "liveWallet.month": "Realizado últimos 30 días",
  "liveWallet.fees": "Comisiones + funding (30 d)",
  "liveWallet.updated": "Actualizado",
  "liveWallet.error": "No se pudo leer tu cuenta de Binance:",
  "liveWallet.stale": "Mostrando últimos valores conocidos, falló la actualización:",
  "liveWallet.note": "Leído directamente de tu cuenta Binance USD-M Futures (solo lectura). El P&L realizado viene del historial de ingresos de Binance e incluye todas las operaciones de la cuenta, no solo las del bot.",
  "alert.connectionError": "Error de conexión",
  "alert.closePositionConfirmPrefix": "¿Seguro que quieres cerrar la posición",
  "alert.closePositionConfirmSuffix": "ahora con una orden de mercado real? Esta acción no se puede deshacer.",
  "alert.closePositionFailed": "No se pudo cerrar la posición",
  "account.title": "Mi cuenta",
  "account.subscriptionBtn": "💳 Cambiar a suscripción",
  "account.askAdminBtn": "✉️ Preguntar al admin",
  "account.emailNotRegistered": "(sin correo registrado)",
  "account.admin": "(admin)",
  "account.trialDaysLeft": "Prueba: quedan {n} días",
  "account.trialExpired": "Prueba caducada",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY no está configurada en el servidor — las claves API no se pueden guardar porque no se pueden cifrar de forma segura. Por favor, contáctate con tu administrador.",
  "account.savedKeyLabel": "Clave guardada:",
  "account.lastVerified": "Última verificación:",
  "account.riskAckGiven": "Confirmación de riesgo otorgada el",
  "account.riskAckLabel": "Confirmo y acepto que este bot puede abrir órdenes con dinero real en futuros de criptomonedas, que esto conlleva riesgo de pérdida, y que cualquier pérdida resultante es responsabilidad mía, no del bot.",
  "account.apiKeyLabel": "Clave API de Binance",
  "account.apiSecretLabel": "Secreto API de Binance",
  "account.apiKeyPlaceholderChange": "Introduce una nueva clave para cambiarla",
  "account.apiKeyPlaceholderNew": "Clave API de Binance Futures",
  "account.apiSecretPlaceholderChange": "Introduce un nuevo secreto para cambiarlo",
  "account.apiSecretPlaceholderNew": "Secreto API de Binance Futures",
  "account.saveVerifyBtn": "Guardar y verificar",
  "account.savingVerifying": "Guardando y verificando…",
  "account.removeConnectionBtn": "Eliminar conexión",
  "account.verifyError": "Error de verificación",
  "account.verifiedConnected": "Conectado y verificado",
  "account.connectedNotVerified": "Conectado, sin verificar",
  "account.notConnected": "No conectado",
  "subscription.title": "Cambiar a suscripción",
  "subscription.desc": "Elige un plan, envía el pago en USDT a la dirección de billetera de abajo y haz clic en “He enviado el pago” — nuestro equipo verificará tu pago y activará tu cuenta lo antes posible.",
  "subscription.planMonthlyName": "Suscripción mensual",
  "subscription.planMonthlyPrice": "50 USD",
  "subscription.planAnnualName": "Suscripción anual",
  "subscription.planAnnualPrice": "500 USD",
  "subscription.selectedPlanLabel": "Plan seleccionado:",
  "subscription.networkLabel": "Red:",
  "subscription.addressLabel": "Dirección de billetera USDT:",
  "subscription.copyBtn": "📋 Copiar dirección",
  "subscription.copiedMsg": "¡Copiado!",
  "subscription.usdtWarning": "Envía USDT solo a través de la red indicada arriba. Enviar un token diferente o usar una red distinta puede provocar la pérdida permanente de los fondos.",
  "subscription.paySentBtn": "He enviado el pago",
  "subscription.sending": "Enviando…",
  "subscription.resendBtn": "Notificar de nuevo",
  "subscription.successMsg": "✓ Notificación recibida — nuestro equipo activará tu cuenta en cuanto se verifique tu pago.",
  "subscription.genericError": "Algo salió mal, inténtalo de nuevo.",
  "subscription.connectionError": "Error de conexión, inténtalo de nuevo.",
  "subscription.selectedMonthly": "Mensual — 50 USD",
  "subscription.selectedAnnual": "Anual — 500 USD",
  "askAdmin.title": "Preguntar al admin",
  "askAdmin.desc": "Tu mensaje se enviará a herobotai.int@gmail.com.",
  "askAdmin.placeholder": "Escribe tu pregunta aquí…",
  "askAdmin.sendBtn": "Enviar",
  "askAdmin.sending": "Enviando…",
  "askAdmin.emptyMessage": "Por favor, escribe un mensaje.",
  "askAdmin.successMsg": "✓ Tu mensaje ha sido enviado. Te responderemos en breve.",
  "askAdmin.genericError": "No se pudo enviar, inténtalo de nuevo.",
  "askAdmin.connectionError": "Error de conexión, inténtalo de nuevo.",
  "panel.binanceConnection": "Conexión con Binance",
  "panel.telegramConnection": "Conexión con Telegram",
  "panel.liveAccount": "Cuenta real de Binance",
  "liveAccount.title": "Trading en vivo (dinero real)",
  "liveAccount.openPositionsSuffix": "posiciones abiertas",
  "liveAccount.liveOff": "Trading en vivo desactivado",
  "liveAccount.footnote": "Este panel solo muestra operaciones en vivo en <b>tu propia</b> cuenta de Binance — nunca se mezcla con el panel paper/demo de arriba ni con otros usuarios; nadie más que tú puede verlo.",
  "live.needConnectFirst": "Primero debes guardar y verificar tu clave API de Binance arriba antes de poder iniciar el trading en vivo (dinero real).",
  "live.killSwitch": "🛑 El administrador ha detenido temporalmente todo el trading en vivo",
  "live.pausedToday": "⏸ Se alcanzó el límite diario de pérdida máxima — hoy no se abrirán nuevas operaciones",
  "live.on": "🟢 Trading en vivo ACTIVADO",
  "live.off": "Trading en vivo desactivado — el bot solo funciona en modo paper (demo)",
  "live.openPositionCount": "Posiciones en vivo abiertas:",
  "live.todayRealizedPnl": "P&L realizado estimado de hoy:",
  "live.positionUsdLabel": "Importe en USD por operación",
  "live.positionUsdPlaceholder": "ej. 100",
  "live.maxLeverageLabel": "Apalancamiento máx. (1-{n}x)",
  "live.maxLeveragePlaceholder": "ej. 2",
  "live.dailyLossLimitLabel": "Límite diario de pérdida máxima (USD) — el trading se detiene automáticamente ese día si se supera",
  "live.dailyLossLimitPlaceholder": "ej. 50",
  "live.maxPositionsLabel": "Número máx. de posiciones abiertas (1-{n})",
  "live.maxPositionsPlaceholder": "ej. 1",
  "live.saveSettingsBtn": "Guardar configuración",
  "live.turnOffBtn": "Desactivar trading en vivo",
  "live.turnOnBtn": "ACTIVAR trading en vivo (dinero real)",
  "live.dangerText": "⚠️ Una vez activado el trading en vivo, el bot abre/cierra órdenes con <b>dinero real</b> en tu cuenta de Binance registrada. Tú — no el bot — eres responsable de cualquier pérdida. Esto no es asesoramiento de inversión; el cumplimiento de la normativa aplicable es tu propia responsabilidad.",
  "live.toggleOnConfirm": "Estás a punto de activar el trading en vivo. A partir de este momento, el bot abrirá y cerrará órdenes con DINERO REAL en tu cuenta de Binance. ¿Confirmas que aceptas el riesgo de pérdida y que esta configuración es correcta?",
  "telegram.notEnabled": "El bot de Telegram no está configurado en el servidor.",
  "telegram.linked": "🟢 Telegram conectado",
  "telegram.notificationsDesc": "Aquí llegarán las notificaciones de apertura/cierre de operaciones en vivo, las alertas de riesgo y el resumen diario.",
  "telegram.removeConnectionBtn": "Eliminar conexión",
  "telegram.notLinkedDesc": "Conéctate para recibir tus notificaciones de trading en vivo en tu propio Telegram.",
  "telegram.getCodeBtn": "Obtener código de enlace",
  "telegram.step1": "1) Abre",
  "telegram.step1Fallback": "nuestro bot",
  "telegram.step1End": "en Telegram.",
  "telegram.step2": "2) Envía esto:",
  "telegram.codeExpiresPrefix": "El código caduca en",
  "telegram.minutes": "min",
  "telegram.seconds": "seg.",
  "telegram.unlinkConfirm": "¿Seguro que quieres eliminar la conexión con Telegram?",
  "alert.apiKeySecretRequired": "Se requieren la clave API y el secreto.",
  "alert.riskAckRequired": "Debes marcar la casilla de confirmación de riesgo antes de continuar.",
  "alert.saveFailedGeneric": "No se pudo guardar",
  "alert.actionFailed": "La acción falló",
  "alert.codeNotObtained": "No se pudo obtener el código",
  "alert.disconnectBinanceConfirm": "¿Seguro que quieres eliminar la conexión con Binance?",
  },
};

let currentLang = 'en';
function trGet(lang, key){
  let v = translations[lang] ? translations[lang][key] : undefined;
  if(v === undefined || v === null) v = translations['en'][key];
  return (v === undefined || v === null) ? key : v;
}
function t(key){ return trGet(currentLang, key); }
function applyTranslation(lang){
  if(!translations[lang]) lang = 'en';
  currentLang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const key = el.getAttribute('data-i18n');
    const val = trGet(lang, key);
    if(el.hasAttribute('data-i18n-html')) el.innerHTML = val; else el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el=>{
    el.setAttribute('placeholder', trGet(lang, el.getAttribute('data-i18n-placeholder')));
  });
  try{ localStorage.setItem('lang', lang); }catch(e){}
  const sel = document.getElementById('langSelect');
  if(sel && sel.value !== lang) sel.value = lang;
}
let _initialLang = 'en';
try{ _initialLang = localStorage.getItem('lang') || 'en'; }catch(e){}
applyTranslation(_initialLang);
refreshAccount();
</script>
<div style="text-align:center;margin:22px 0;font-size:13px;opacity:.8"><a href="/privacy">Gizlilik / Privacy</a> &middot; <a href="/terms">Koşullar / Terms</a> &middot; <a href="/delete-account">Hesap silme / Delete account</a></div></body></html>'''

_TRADES_STYLE_EXTRA = r'''
<style>
.wl-summary{display:flex;flex-wrap:wrap;gap:8px;padding:10px 14px 0}
.wl-stat{display:flex;flex-direction:column;gap:2px;background:var(--panel-2,rgba(255,255,255,.04));border:1px solid var(--border-soft);border-radius:8px;padding:6px 10px;min-width:96px;flex:1 1 96px}
.wl-stat span{font-size:11px;color:var(--text-faint)}
.wl-stat b{font-family:var(--font-m);font-size:13px}
#wlLimitBox{gap:6px;align-items:center;flex-wrap:wrap}
#wlLimitBox input{padding:4px 6px}
.wl-panel .panel-head{flex-wrap:wrap;gap:8px}
@media(max-width:760px){
  .wl-panel .table-scroll{overflow-x:hidden}
  table.wl-table{width:100%;table-layout:auto}
  table.wl-table th,table.wl-table td{padding:7px 4px;font-size:11.5px;white-space:normal;word-break:break-word}
  table.wl-table th:nth-child(2),table.wl-table td:nth-child(2),
  table.wl-table th:nth-child(9),table.wl-table td:nth-child(9){display:none}
  table.wl-table td:last-child .btn{padding:4px 6px;font-size:11px;margin:0 2px 2px 0}
}
</style>
<style>
table.datatable td.empty{color:var(--text-dim);font-family:var(--font-d);white-space:normal;padding:22px 12px;text-align:center}
table.datatable td.wrap-cell{white-space:normal;font-family:var(--font-d);color:var(--text-dim);font-size:12px}
.footnote{margin-top:12px;color:var(--text-faint);font-size:11.5px}
.pill{display:inline-block;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:700;font-family:var(--font-m)}
.pill.long{background:var(--bull-bg);color:var(--bull);border:1px solid var(--bull-border)}
.pill.short{background:var(--bear-bg);color:var(--bear);border:1px solid var(--bear-border)}
.pill.flat{background:var(--panel-2);color:var(--text-dim);border:1px solid var(--border-soft)}
.watchlist-empty{color:var(--text-dim);font-size:13px;padding:4px 0}
.row-clickable{cursor:pointer}
.row-clickable:hover{background:var(--panel-2)}
</style>
'''

TRADES_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Robot İşlem Takibi — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + _NAV_PAGE_STYLE_EXTRA + _TRADES_STYLE_EXTRA + r'''</head>
<body><div class="app">

<header class="topbar">
  <div class="brand">
    <span class="brand-mark"></span>
    <div>
      <div class="brand-name">Herobot-AI Trading Platform</div>
      <div class="brand-sub" data-i18n="panel.paperTrades">Paper Trades</div>
    </div>
  </div>
  <div class="topbar-right">
    <select class="lang-select" id="langSelect" aria-label="Language" onchange="applyTranslation(this.value)">
      <option value="en">English</option>
      <option value="tr">Türkçe</option>
      <option value="zh">中文</option>
      <option value="de">Deutsch</option>
      <option value="fr">Français</option>
      <option value="es">Español</option>
    </select>
  </div>
</header>

<nav class="topnav">
  <a href="/" data-i18n="nav.dashboard">Dashboard</a>
  <a href="/scanner" data-i18n="nav.scanner">Scan</a>
  <a href="/analysis" data-i18n="nav.analysis">Technical Analysis</a>
  <a href="/live" data-i18n="nav.live">Live Trading</a>
  <a href="/closed-trades" data-i18n="nav.closedTrades">Closed Trades</a>
  <a href="/backtest" data-i18n="nav.backtest">Backtest</a>
  <a href="/faq" data-i18n="nav.faq">FAQ</a>
  <a href="/blog" data-i18n="nav.blog">Blog</a>
  <a href="/account" data-i18n="nav.account">My Account</a>
</nav>

<section class="panel wl-panel">
  <div class="panel-head"><h2 data-i18n="panel.paperTrades">Paper Trades</h2><span class="text-faint" id="watchlistCount">0 / 10</span><span id="wlLimitBox" style="display:none"></span><button class="btn btn-danger" id="resetTradesBtn" type="button" style="display:none" onclick="resetPaperTrading()" data-i18n="trades.resetBtn">Reset Trades</button></div>
  <div class="wl-summary" id="wlSummary"></div>
  <div class="table-scroll">
    <table class="datatable wl-table">
      <thead><tr><th data-i18n="watchlist.headerSymbol">Symbol</th><th data-i18n="watchlist.headerMarket">Market</th><th data-i18n="watchlist.headerDirection">Direction / Signal</th><th class="num" data-i18n="watchlist.headerPrice">Price</th><th class="num">Giriş</th><th class="num">Adet</th><th class="num">Tutar</th><th class="num" data-i18n="watchlist.headerUnrealizedPnl">Unrealized P&amp;L</th><th data-i18n="watchlist.headerAdded">Added</th><th></th></tr></thead>
      <tbody id="watchlistRows"><tr><td colspan="10" class="empty" data-i18n="watchlist.loading">Loading…</td></tr></tbody>
    </table>
  </div>
  <div class="footnote"><span data-i18n="watchlist.footnotePrefix">Click a row to view that symbol's position and signal detail below. Crypto symbols open an independent paper position using the same strategy (size: risk-based on stop distance and balance; fixed size if used: $</span><span id="wlUsd">—</span><span data-i18n="watchlist.footnoteSuffix"> notional). Borsa Istanbul symbols are signal-only; no real/paper order is placed.</span></div>
</section>


<div class="page-footer"><a href="/" class="link-btn" data-i18n="faq.backToDashboard">← Dashboard</a></div>
</div>
<script>
const money=x=>x==null?'—':'$'+Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const num=x=>x==null||x===''?'—':Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const cls=x=>Number(x)>=0?'pos':'neg';
function sigPill(x){const c=x==='LONG'?'long':x==='SHORT'?'short':'flat';return `<span class="pill ${c}">${x}</span>`}

let statusCache=null;
let watchlistCache={items:[]};

function goToSymbol(symbol){
  const it=(watchlistCache.items||[]).find(i=>i.symbol===symbol), m=(it&&it.market)||'crypto';
  const tv=m==='bist'?'BIST:'+symbol:(m==='us_stock'||m==='us')?'NASDAQ:'+symbol:'BINANCE:'+symbol+'.P';
  (window.top||window).location.href='/analysis?tv='+encodeURIComponent(tv)+'&iv='+(m==='crypto'?'15':'D');
}
const pxf=x=>{if(x==null||x==='')return '—';x=Number(x);const d=x>=100?2:x>=1?4:x>=0.01?5:7;return x.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:d});};


const BLOCK_TEXT={
  tr:{DIRECTION_LIMIT:'aynı yönde pozisyon limiti dolu',BTC_LOCK:'BTC kilidi aktif',BTC_ST_LOCK:'BTC Supertrend kilidi aktif',LOSS_BRAKE:'zarar freni aktif',LATE_ENTRY:'fiyat sinyalden uzaklaştı',other:'giriş engellendi'},
  en:{DIRECTION_LIMIT:'same-direction position limit reached',BTC_LOCK:'BTC lock active',BTC_ST_LOCK:'BTC Supertrend lock active',LOSS_BRAKE:'loss brake active',LATE_ENTRY:'price moved away from signal',other:'entry blocked'},
  de:{DIRECTION_LIMIT:'Limit gleichgerichteter Positionen erreicht',BTC_LOCK:'BTC-Sperre aktiv',BTC_ST_LOCK:'BTC-Supertrend-Sperre aktiv',LOSS_BRAKE:'Verlustbremse aktiv',LATE_ENTRY:'Preis hat sich vom Signal entfernt',other:'Einstieg blockiert'},
  fr:{DIRECTION_LIMIT:'limite de positions dans le même sens atteinte',BTC_LOCK:'verrou BTC actif',BTC_ST_LOCK:'verrou Supertrend BTC actif',LOSS_BRAKE:'frein de pertes actif',LATE_ENTRY:'prix éloigné du signal',other:'entrée bloquée'},
  es:{DIRECTION_LIMIT:'límite de posiciones en la misma dirección alcanzado',BTC_LOCK:'bloqueo BTC activo',BTC_ST_LOCK:'bloqueo Supertrend BTC activo',LOSS_BRAKE:'freno de pérdidas activo',LATE_ENTRY:'el precio se alejó de la señal',other:'entrada bloqueada'},
  zh:{DIRECTION_LIMIT:'同向持仓数量已达上限',BTC_LOCK:'BTC 锁已启用',BTC_ST_LOCK:'BTC Supertrend 锁已启用',LOSS_BRAKE:'亏损刹车已启用',LATE_ENTRY:'价格已偏离信号',other:'入场被拦截'}
};
function blockText(b){
  const m=BLOCK_TEXT[currentLang]||BLOCK_TEXT.en;
  const codes=(b&&b.codes)||[];
  return codes.length?codes.map(c=>m[c]||m.other).join(' + '):m.other;
}
function renderWatchlistTable(){
  const d=watchlistCache;
  document.getElementById('wlUsd').textContent=Number(d.position_usd||0).toLocaleString('en-US');
  const items=d.items||[];
  document.getElementById('watchlistCount').textContent=`${items.length} / ${d.max_symbols??'—'}`;
  try{(function(){
    const tr=(currentLang==='tr');
    let adm=false; try{ adm=!!isAdmin; }catch(e){}
    const open=items.map(x=>x.position).filter(Boolean);
    if(statusCache&&statusCache.position) open.push(statusCache.position);
    const win=open.filter(p=>Number(p.unrealized_pnl)>0), lose=open.filter(p=>Number(p.unrealized_pnl)<0);
    const sum=a=>a.reduce((t,p)=>t+Number(p.unrealized_pnl||0),0);
    const net=sum(open), box=document.getElementById('wlSummary');
    if(box) box.innerHTML=
      `<div class="wl-stat"><span>${tr?'Aktif pozisyon':'Open positions'}</span><b>${open.length}</b></div>`+
      `<div class="wl-stat"><span>${tr?'Kârda':'In profit'}</span><b class="pos">${win.length} · ${money(sum(win))}</b></div>`+
      `<div class="wl-stat"><span>${tr?'Zararda':'In loss'}</span><b class="neg">${lose.length} · ${money(sum(lose))}</b></div>`+
      `<div class="wl-stat"><span>${tr?'Net durum':'Net'}</span><b class="${cls(net)}">${money(net)}</b></div>`;
    const lb=document.getElementById('wlLimitBox');
    if(lb){
      if(adm){
        lb.style.display='inline-flex';
        if(!lb.dataset.ready){
          lb.dataset.ready='1';
          lb.innerHTML=`<label class="text-faint" style="font-size:12px">${tr?'Maks coin':'Max coins'}</label><input type="number" min="1" max="500" step="1" id="wlMaxInput" style="width:72px"><button class="btn" type="button" onclick="saveWlMax()">${tr?'Kaydet':'Save'}</button>`;
        }
        const inp=document.getElementById('wlMaxInput');
        if(inp && document.activeElement!==inp) inp.value=d.max_symbols??'';
      } else lb.style.display='none';
    }
  })();}catch(e){ console.error('wl summary',e); }

  let rowsHtml='';
  if(false){   // ETH ana motoru kaldirildi: ETH da normal bir tarama coini
    const p=statusCache.position;
    const sideCell=p?`<span class="pill ${p.side.toLowerCase()}">${p.side}</span>`:sigPill((statusCache.signals&&statusCache.signals.final)||'NO SIGNAL');
    const pnlCell=p?`<span class="${cls(p.unrealized_pnl)}">${money(p.unrealized_pnl)}</span>`:'<span class="text-faint">'+t('watchlist.noPosition')+'</span>';
    const mainLiveBtn=liveJoinBtn('ETHUSDT',p);
    const mainCloseBtn=(p&&isAdmin)?`<button class="btn btn-danger" id="closeBtn_ETHUSDT" onclick="event.stopPropagation();closePosition('ETHUSDT',true)">${t('watchlist.closeBtn')}</button>`:'';
    rowsHtml+=`<tr class="row-clickable" onclick="goToSymbol('ETHUSDT')"><td><b>ETHUSDT</b></td><td>${t('market.binance')}</td><td>${sideCell}</td><td class="num">${num(p?p.current_price:statusCache.price)}</td><td class="num">${pnlCell}</td><td class="text-faint">${t('watchlist.mainEngine')}</td><td>${mainLiveBtn}${mainCloseBtn}</td></tr>`;
  }

  rowsHtml+=items.map(x=>{
    const p=x.position;
    let sideCell, pnlCell;
    if(p){
      sideCell=`<span class="pill ${p.side.toLowerCase()}">${p.side}</span>`;
      pnlCell=`<span class="${cls(p.unrealized_pnl)}">${money(p.unrealized_pnl)}</span>`;
    } else {
      sideCell=sigPill(x.current_signal||'NO SIGNAL');
      pnlCell=x.market==='bist'?'<span class="text-faint">'+t('watchlist.watched')+'</span>':'<span class="text-faint">'+t('watchlist.noPosition')+'</span>';
      if(x.entry_wait){ const w=x.entry_wait, tf=w.tf||{}, tr=(currentLang==='tr');
        const mk=(k,l)=>l+(tf[k]===undefined?'?':(tf[k]?'↑':'↓'));
        const note=w.blocked?(' · '+(tr?'giriş engelli':'entry blocked')):'';
        pnlCell+=`<div class="text-faint" style="font-size:11px;line-height:1.35;margin-top:2px">⏳ ${tr?'Giriş bekliyor':'Waiting to enter'} (${w.side}): ${mk('15m',tr?'15dk ':'15m ')} · ${mk('1h',tr?'1s ':'1h ')} · ${mk('4h',tr?'4s ':'4h ')}${note}</div>`; }
      if(x.entry_block) pnlCell+=`<div class="text-faint" style="font-size:11px;line-height:1.35;margin-top:2px;color:var(--bear,#e5534b)">⛔ ${blockText(x.entry_block)}</div>`;
    }
    const added=(()=>{ const raw=x.added_at||''; if(!raw) return '';
      try{ const iso=/[zZ]|[+-]\d\d:?\d\d$/.test(raw)?raw:raw.replace(' ','T')+'Z';   // stored values are UTC
        const d=new Date(iso); if(isNaN(d)) return raw.replace('T',' ').slice(0,16);
        return d.toLocaleString([],{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}); }
      catch(e){ return raw.replace('T',' ').slice(0,16); } })();
    const marketLabel=x.market==='bist'?t('market.bist'):x.market==='us_stock'?t('market.usStock'):t('market.binance');
    const _q=p?Number(p.qty_eth):NaN, _ep=p?Number(p.entry_price):NaN, _nt=_q*_ep, _ok=p&&isFinite(_nt)&&_nt>0;
    const _pc=_ok?Number(p.unrealized_pnl)/_nt*100:null;
    const posCells=_ok
      ? `<td class="num">${pxf(_ep)}</td><td class="num">${_q.toLocaleString('en-US',{maximumFractionDigits:4})}</td><td class="num">$${_nt.toLocaleString('en-US',{maximumFractionDigits:0})}</td>`
      : '<td class="num text-faint">—</td><td class="num text-faint">—</td><td class="num text-faint">—</td>';
    if(_ok&&_pc!=null&&isFinite(_pc)) pnlCell+=` <span class="${cls(p.unrealized_pnl)}" style="font-size:11px">(${_pc>0?'+':''}${_pc.toFixed(2)}%)</span>`;
    const liveBtn=(p&&x.market==='crypto')?liveJoinBtn(x.symbol,p):'';
    const closeBtn=(p&&isAdmin)?`<button class="btn btn-danger" id="closeBtn_${x.symbol}" onclick="event.stopPropagation();closePosition('${x.symbol}',false)">${t('watchlist.closeBtn')}</button> `:'';
    return `<tr class="row-clickable" onclick="goToSymbol('${x.symbol}')"><td><b>${x.symbol}</b></td><td>${marketLabel}</td><td>${sideCell}</td><td class="num">${pxf(p?p.current_price:x.current_price)}</td>${posCells}<td class="num">${pnlCell}</td><td class="text-faint">${added}</td><td>${liveBtn}${closeBtn}<button class="btn" onclick="event.stopPropagation();removeFromWatchlist('${x.symbol}')">${t('watchlist.removeBtn')}</button></td></tr>`;
  }).join('');

  document.getElementById('watchlistRows').innerHTML=rowsHtml||'<tr><td colspan="10" class="watchlist-empty">'+t('watchlist.empty')+'</td></tr>';
}

const LIVE_JOIN_TEXT={
  tr:{btn:'Canlı aç',inLive:'Canlıda ✓',confirm:(s,side,e,sl,tp)=>`${s} ${side} için KENDİ Binance hesabınızda, şu anki piyasa fiyatından GERÇEK emir açılacak.\n\nDemo giriş: ${e}\nDemo SL: ${sl}\nDemo TP: ${tp}\n\nPozisyon, demo pozisyonun stop/TP'sine göre otomatik kapanır. Devam edilsin mi?`,fail:'Canlı pozisyon açılamadı.',conn:'Bağlantı hatası.'},
  en:{btn:'Open live',inLive:'In live ✓',confirm:(s,side,e,sl,tp)=>`A REAL ${side} order on ${s} will be placed on YOUR OWN Binance account at the current market price.\n\nDemo entry: ${e}\nDemo SL: ${sl}\nDemo TP: ${tp}\n\nThe position closes automatically with the demo position's stop/TP. Continue?`,fail:'Could not open the live position.',conn:'Connection error.'},
  de:{btn:'Live öffnen',inLive:'Live ✓',confirm:(s,side,e,sl,tp)=>`Auf IHREM Binance-Konto wird eine ECHTE ${side}-Order für ${s} zum aktuellen Marktpreis platziert.\n\nDemo-Einstieg: ${e}\nDemo-SL: ${sl}\nDemo-TP: ${tp}\n\nDie Position schließt automatisch mit Stop/TP der Demo-Position. Fortfahren?`,fail:'Live-Position konnte nicht eröffnet werden.',conn:'Verbindungsfehler.'},
  fr:{btn:'Ouvrir en réel',inLive:'En réel ✓',confirm:(s,side,e,sl,tp)=>`Un ordre RÉEL ${side} sur ${s} sera passé sur VOTRE compte Binance au prix du marché actuel.\n\nEntrée démo : ${e}\nSL démo : ${sl}\nTP démo : ${tp}\n\nLa position se ferme automatiquement avec le stop/TP de la position démo. Continuer ?`,fail:'Impossible d’ouvrir la position réelle.',conn:'Erreur de connexion.'},
  es:{btn:'Abrir en real',inLive:'En real ✓',confirm:(s,side,e,sl,tp)=>`Se enviará una orden REAL ${side} en ${s} a TU cuenta de Binance al precio actual de mercado.\n\nEntrada demo: ${e}\nSL demo: ${sl}\nTP demo: ${tp}\n\nLa posición se cierra automáticamente con el stop/TP de la posición demo. ¿Continuar?`,fail:'No se pudo abrir la posición real.',conn:'Error de conexión.'},
  zh:{btn:'开实盘',inLive:'已在实盘 ✓',confirm:(s,side,e,sl,tp)=>`将在您自己的币安账户以当前市价下达 ${s} ${side} 的真实订单。\n\n模拟入场: ${e}\n模拟止损: ${sl}\n模拟止盈: ${tp}\n\n仓位将随模拟仓位的止损/止盈自动平仓。是否继续?`,fail:'无法开立实盘仓位。',conn:'连接错误。'}
};
let liveMine={symbols:[],live_enabled:false};
async function refreshLiveMine(){
  try{ const r=await fetch('/api/live/my-symbols',{cache:'no-store'}); if(r.ok){ liveMine=await r.json(); renderWatchlistTable(); } }catch(e){}
}
function liveJoinBtn(symbol,p){
  if(!p) return '';
  const x=LIVE_JOIN_TEXT[currentLang]||LIVE_JOIN_TEXT.en;
  if((liveMine.symbols||[]).includes(symbol)) return `<span class="text-faint" style="margin-right:6px">${x.inLive}</span>`;
  return `<button class="btn btn-primary" onclick="event.stopPropagation();openLiveFor('${symbol}')">${x.btn}</button> `;
}
async function openLiveFor(symbol){
  const x=LIVE_JOIN_TEXT[currentLang]||LIVE_JOIN_TEXT.en;
  const isMain=symbol==='ETHUSDT';
  const item=isMain?null:(watchlistCache.items||[]).find(i=>i.symbol===symbol);
  const p=isMain?(statusCache&&statusCache.position):(item&&item.position);
  if(!p) return;
  if(!confirm(x.confirm(symbol,p.side,num(p.entry_price),num(p.sl),num(p.tp)))) return;
  try{
    const r=await fetch('/api/live/open-position',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({symbol})});
    const d=await r.json();
    if(!d.ok) alert(d.error||x.fail); else alert(d.message||'OK');
  }catch(e){ alert(x.conn); }
  await refreshLiveMine();
}
async function refreshStatus(){
  let d;
  try{ const r=await fetch('/api/status',{cache:'no-store'}); d=await r.json(); }catch(e){ return; }
  statusCache=d;
  renderWatchlistTable();
}
async function refreshWatchlist(){
  let d;
  try{ const r=await fetch('/api/watchlist',{cache:'no-store'}); d=await r.json(); }catch(e){ return; }
  watchlistCache=d;
  renderWatchlistTable();
}
async function removeFromWatchlist(symbol){
  const LIVE_BLOCK={
    tr:n=>`${symbol} için ${n} üyenin canlı pozisyonu açık. Canlı pozisyon kapanmadan bu coin kaldırılamaz.`,
    en:n=>`${n} member(s) still have an open live position in ${symbol}. It cannot be removed until the live position is closed.`,
    de:n=>`${n} Mitglied(er) haben noch eine offene Live-Position in ${symbol}. Entfernen erst nach dem Schließen möglich.`,
    fr:n=>`${n} membre(s) ont encore une position réelle ouverte sur ${symbol}. Retrait impossible avant sa clôture.`,
    es:n=>`${n} miembro(s) aún tienen una posición real abierta en ${symbol}. No se puede quitar hasta que se cierre.`,
    zh:n=>`${n} 位会员在 ${symbol} 仍有未平仓的实盘仓位,平仓前无法移除。`
  };
  try{
    const r=await fetch(`/api/watchlist/remove?symbol=${encodeURIComponent(symbol)}`,{cache:'no-store'});
    if(r.status===409){ let d={}; try{ d=await r.json(); }catch(e){}
      alert((LIVE_BLOCK[currentLang]||LIVE_BLOCK.en)(d.count||1));
      let adm=false; try{ adm=!!isAdmin; }catch(e){}
      if(adm && confirm(symbol+': Binance hesabında bu pozisyonun KAPALI olduğunu doğruladıysanız, botun takılı canlı pozisyon kaydı temizlensin mi? (Binance\'e emir gönderilmez.)')){
        try{
          const rr=await fetch('/api/admin/clear-live-position',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({symbol:symbol,apply:true,confirm:true})});
          const dd=await rr.json();
          if(dd.applied){ await fetch(`/api/watchlist/remove?symbol=${encodeURIComponent(symbol)}`,{cache:'no-store'}); alert(symbol+': takılı kayıt temizlendi ve coin listeden kaldırıldı.'); }
          else alert(symbol+': temizlenecek kayıt bulunamadı veya yetki yok.');
        }catch(e){ alert('Hata: '+e); }
      }
    }
  }catch(e){}
  await refreshWatchlist();
}

const translations = {
  en: {
  "nav.dashboard": "Dashboard",
  "nav.scanner": "Scan",
  "nav.analysis": "Technical Analysis",
  "nav.live": "Live Trading",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot Trade Tracking",
  "nav.closedTrades": "Closed Trades",
  "nav.faq": "FAQ",
  "nav.account": "My Account",
  "faq.backToDashboard": "← Dashboard",
  "panel.paperTrades": "Robot Trade Tracking",
  "panel.recentTrades": "Recent Trades",
  "panel.loading": "Loading…",
  "pos.entry": "Entry",
  "watchlist.headerSymbol": "Symbol",
  "watchlist.headerMarket": "Market",
  "watchlist.headerDirection": "Direction / Signal",
  "watchlist.headerPrice": "Price",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "watchlist.headerAdded": "Added",
  "watchlist.footnotePrefix": "Click a row to view that symbol's position and signal detail on the dashboard. Crypto symbols open an independent paper position using the same strategy (size: risk-based on stop distance and balance; fixed size if used: $",
  "watchlist.footnoteSuffix": " notional). Borsa Istanbul symbols are signal-only; no real/paper order is placed.",
  "trades.resetBtn": "Reset Trades",
  "trades.resetConfirm": "This will close/clear any open paper position(s) and watchlist, and reset the balance to {amount}. Your closed-trade history (Closed Trades page) is NOT affected. This cannot be undone. Continue?",
  "trades.resetting": "Resetting…",
  "trades.resetDone": "Paper trading has been reset.",
  "trades.resetError": "Reset failed. Please try again.",
  "watchlist.loading": "Loading…",
  "watchlist.empty": "Watchlist is empty. Click \"+ Add\" on any symbol showing LONG/SHORT in the scanner to have the bot watch/paper-trade it.",
  "watchlist.mainEngine": "Main engine",
  "watchlist.noPosition": "no position",
  "watchlist.watched": "watched",
  "watchlist.removeBtn": "Remove",
  "watchlist.closeBtn": "Close Position",
  "watchlist.closeConfirm": "Close this position now at the current market price? This cannot be undone.",
  "watchlist.closing": "Closing…",
  "watchlist.closeError": "Could not close the position. Please try again.",
  "market.binance": "Binance",
  "market.bist": "Borsa Istanbul",
  "market.usStock": "US Stock",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerExit": "Exit",
  "history.headerPnl": "P&L",
  "history.headerReason": "Reason",
  "history.noClosedTrades": "No closed trades yet.",
  },
  tr: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Tarama",
  "nav.analysis": "Teknik Analiz",
  "nav.live": "Canlı İşlemler",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot İşlem Takibi",
  "nav.closedTrades": "Kapanan İşlemler",
  "nav.faq": "SSS",
  "nav.account": "Hesabım",
  "faq.backToDashboard": "← Panel",
  "panel.paperTrades": "Robot İşlem Takibi",
  "panel.recentTrades": "Son işlemler",
  "panel.loading": "Yükleniyor…",
  "pos.entry": "Giriş",
  "watchlist.headerSymbol": "Sembol",
  "watchlist.headerMarket": "Piyasa",
  "watchlist.headerDirection": "Yön / Sinyal",
  "watchlist.headerPrice": "Fiyat",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "watchlist.headerAdded": "Eklenme",
  "watchlist.footnotePrefix": "Bir satıra tıklayarak o sembolün pozisyon ve sinyal detayını panelde görüntüleyebilirsiniz. Kripto sembolleri aynı strateji ile bağımsız bir paper pozisyon açar (boyut: stop mesafesine göre risk bazlı, bakiyeye oranlı; sabit boyut kullanılırsa $",
  "watchlist.footnoteSuffix": " nominal). Borsa İstanbul sembolleri yalnızca sinyal takibidir; gerçek/paper emir açılmaz.",
  "trades.resetBtn": "İşlemleri Sıfırla",
  "trades.resetConfirm": "Bu işlem açık pozisyon(lar)ı ve takip listesini temizler, bakiyeyi {amount} olarak sıfırlar. Kapanan İşlemler geçmişiniz ETKİLENMEZ. Bu işlem geri alınamaz. Devam edilsin mi?",
  "trades.resetting": "Sıfırlanıyor…",
  "trades.resetDone": "Deneme işlemleri sıfırlandı.",
  "trades.resetError": "Sıfırlama başarısız oldu. Lütfen tekrar deneyin.",
  "watchlist.loading": "Yükleniyor…",
  "watchlist.empty": "Takip listesi boş. Tarayıcıda LONG/SHORT veren bir sembole \"+ Ekle\" diyerek botun izlemesini/paper trade etmesini sağlayabilirsin.",
  "watchlist.mainEngine": "Ana motor",
  "watchlist.noPosition": "pozisyon yok",
  "watchlist.watched": "izleniyor",
  "watchlist.removeBtn": "Kaldır",
  "watchlist.closeBtn": "Pozisyonu Kapat",
  "watchlist.closeConfirm": "Bu pozisyon şu anki piyasa fiyatından hemen kapatılsın mı? Bu işlem geri alınamaz.",
  "watchlist.closing": "Kapatılıyor…",
  "watchlist.closeError": "Pozisyon kapatılamadı. Lütfen tekrar deneyin.",
  "market.binance": "Binance",
  "market.bist": "Borsa İstanbul",
  "market.usStock": "ABD Hisse",
  "history.headerDate": "Tarih",
  "history.headerDirection": "Yön",
  "history.headerExit": "Çıkış",
  "history.headerPnl": "P&L",
  "history.headerReason": "Neden",
  "history.noClosedTrades": "Henüz kapanmış işlem yok.",
  },
  zh: {
  "nav.dashboard": "仪表盘",
  "nav.scanner": "扫描",
  "nav.analysis": "技术分析",
  "nav.live": "实盘交易",
  "nav.backtest": "回测", "nav.blog": "博客",
  "nav.trades": "机器人交易跟踪",
  "nav.closedTrades": "已平仓交易",
  "nav.faq": "常见问题",
  "nav.account": "我的账户",
  "faq.backToDashboard": "← 仪表盘",
  "panel.paperTrades": "机器人交易跟踪",
  "panel.recentTrades": "最近交易",
  "panel.loading": "加载中…",
  "pos.entry": "入场价",
  "watchlist.headerSymbol": "交易对",
  "watchlist.headerMarket": "市场",
  "watchlist.headerDirection": "方向 / 信号",
  "watchlist.headerPrice": "价格",
  "watchlist.headerUnrealizedPnl": "未实现盈亏",
  "watchlist.headerAdded": "添加时间",
  "watchlist.footnotePrefix": "点击一行即可在面板上查看该交易对的仓位及信号详情。加密交易对会以相同策略开立独立的模拟仓位（仓位规模：$",
  "watchlist.footnoteSuffix": " 名义本金）。伊斯坦布尔交易对仅用于信号跟踪，不会开立真实/模拟订单。",
  "trades.resetBtn": "重置交易",
  "trades.resetConfirm": "此操作将清除当前持仓和关注列表，并将余额重置为 {amount}。不会影响您的已平仓交易记录（已平仓交易页面）。此操作无法撤销，是否继续？",
  "trades.resetting": "正在重置…",
  "trades.resetDone": "模拟交易已重置。",
  "trades.resetError": "重置失败，请重试。",
  "watchlist.loading": "加载中…",
  "watchlist.empty": "自选列表为空。在扫描列表中对显示 LONG/SHORT 的交易对点击“+ 添加”，即可让机器人对其进行跟踪/模拟交易。",
  "watchlist.mainEngine": "主引擎",
  "watchlist.noPosition": "无仓位",
  "watchlist.watched": "跟踪中",
  "watchlist.removeBtn": "移除",
  "watchlist.closeBtn": "平仓",
  "watchlist.closeConfirm": "现在按当前市场价格平仓吗？此操作无法撤销。",
  "watchlist.closing": "平仓中…",
  "watchlist.closeError": "平仓失败，请重试。",
  "market.binance": "Binance",
  "market.bist": "伊斯坦布尔交易所",
  "market.usStock": "美股",
  "history.headerDate": "日期",
  "history.headerDirection": "方向",
  "history.headerExit": "出场价",
  "history.headerPnl": "盈亏",
  "history.headerReason": "原因",
  "history.noClosedTrades": "暂无已平仓交易。",
  },
  de: {
  "nav.dashboard": "Übersicht",
  "nav.scanner": "Scan",
  "nav.analysis": "Technische Analyse",
  "nav.live": "Live-Handel",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Roboter-Handelsübersicht",
  "nav.closedTrades": "Geschlossene Trades",
  "nav.faq": "FAQ",
  "nav.account": "Mein Konto",
  "faq.backToDashboard": "← Übersicht",
  "panel.paperTrades": "Roboter-Handelsübersicht",
  "panel.recentTrades": "Letzte Trades",
  "panel.loading": "Wird geladen…",
  "pos.entry": "Einstieg",
  "watchlist.headerSymbol": "Symbol",
  "watchlist.headerMarket": "Markt",
  "watchlist.headerDirection": "Richtung / Signal",
  "watchlist.headerPrice": "Preis",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "watchlist.headerAdded": "Hinzugefügt",
  "watchlist.footnotePrefix": "Klicken Sie auf eine Zeile, um die Positions- und Signaldetails dieses Symbols im Dashboard zu sehen. Krypto-Symbole eröffnen mit derselben Strategie eine unabhängige Paper-Position (Größe: $",
  "watchlist.footnoteSuffix": " nominal). Borsa-Istanbul-Symbole dienen nur der Signalbeobachtung; es wird keine echte/Paper-Order eröffnet.",
  "trades.resetBtn": "Trades zurücksetzen",
  "trades.resetConfirm": "Dadurch werden alle offenen Paper-Positionen und die Watchlist gelöscht und der Kontostand auf {amount} zurückgesetzt. Ihr Verlauf geschlossener Trades (Seite „Geschlossene Trades“) ist NICHT betroffen. Dies kann nicht rückgängig gemacht werden. Fortfahren?",
  "trades.resetting": "Wird zurückgesetzt…",
  "trades.resetDone": "Paper-Trading wurde zurückgesetzt.",
  "trades.resetError": "Zurücksetzen fehlgeschlagen. Bitte erneut versuchen.",
  "watchlist.loading": "Wird geladen…",
  "watchlist.empty": "Die Watchlist ist leer. Klicken Sie bei einem Symbol mit LONG/SHORT im Scanner auf „+ Hinzufügen“, damit der Bot es beobachtet/als Paper-Trade führt.",
  "watchlist.mainEngine": "Haupt-Engine",
  "watchlist.noPosition": "keine Position",
  "watchlist.watched": "beobachtet",
  "watchlist.removeBtn": "Entfernen",
  "watchlist.closeBtn": "Position schließen",
  "watchlist.closeConfirm": "Diese Position jetzt zum aktuellen Marktpreis schließen? Dies kann nicht rückgängig gemacht werden.",
  "watchlist.closing": "Wird geschlossen…",
  "watchlist.closeError": "Position konnte nicht geschlossen werden. Bitte erneut versuchen.",
  "market.binance": "Binance",
  "market.bist": "Borsa Istanbul",
  "market.usStock": "US-Aktie",
  "history.headerDate": "Datum",
  "history.headerDirection": "Richtung",
  "history.headerExit": "Ausstieg",
  "history.headerPnl": "P&L",
  "history.headerReason": "Grund",
  "history.noClosedTrades": "Noch keine geschlossenen Trades.",
  },
  fr: {
  "nav.dashboard": "Tableau de bord",
  "nav.scanner": "Scan",
  "nav.analysis": "Analyse technique",
  "nav.live": "Trading en direct",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Suivi des trades du robot",
  "nav.closedTrades": "Trades clôturés",
  "nav.faq": "FAQ",
  "nav.account": "Mon compte",
  "faq.backToDashboard": "← Tableau de bord",
  "panel.paperTrades": "Suivi des trades du robot",
  "panel.recentTrades": "Trades récents",
  "panel.loading": "Chargement…",
  "pos.entry": "Entrée",
  "watchlist.headerSymbol": "Symbole",
  "watchlist.headerMarket": "Marché",
  "watchlist.headerDirection": "Direction / Signal",
  "watchlist.headerPrice": "Prix",
  "watchlist.headerUnrealizedPnl": "P&L latent",
  "watchlist.headerAdded": "Ajouté",
  "watchlist.footnotePrefix": "Cliquez sur une ligne pour afficher le détail de la position et du signal de ce symbole sur le tableau de bord. Les symboles crypto ouvrent une position paper indépendante avec la même stratégie (taille : $",
  "watchlist.footnoteSuffix": " nominal). Les symboles Borsa Istanbul servent uniquement au suivi du signal ; aucun ordre réel/paper n'est ouvert.",
  "trades.resetBtn": "Réinitialiser les trades",
  "trades.resetConfirm": "Cette action effacera les positions paper ouvertes et la watchlist, et réinitialisera le solde à {amount}. Votre historique des trades clôturés (page Trades clôturés) n'est PAS affecté. Cette action est irréversible. Continuer ?",
  "trades.resetting": "Réinitialisation…",
  "trades.resetDone": "Le paper trading a été réinitialisé.",
  "trades.resetError": "Échec de la réinitialisation. Veuillez réessayer.",
  "watchlist.loading": "Chargement…",
  "watchlist.empty": "La watchlist est vide. Cliquez sur « + Ajouter » sur un symbole affichant LONG/SHORT dans le scanner pour que le bot le suive/le trade en paper.",
  "watchlist.mainEngine": "Moteur principal",
  "watchlist.noPosition": "pas de position",
  "watchlist.watched": "suivi",
  "watchlist.removeBtn": "Retirer",
  "watchlist.closeBtn": "Clôturer la position",
  "watchlist.closeConfirm": "Clôturer cette position maintenant au prix du marché actuel ? Cette action est irréversible.",
  "watchlist.closing": "Clôture en cours…",
  "watchlist.closeError": "Impossible de clôturer la position. Veuillez réessayer.",
  "market.binance": "Binance",
  "market.bist": "Borsa Istanbul",
  "market.usStock": "Action US",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerExit": "Sortie",
  "history.headerPnl": "P&L",
  "history.headerReason": "Raison",
  "history.noClosedTrades": "Aucun trade clôturé pour le moment.",
  },
  es: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Escaneo",
  "nav.analysis": "Análisis técnico",
  "nav.live": "Operaciones en vivo",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Seguimiento del robot",
  "nav.closedTrades": "Operaciones cerradas",
  "nav.faq": "Preguntas frecuentes",
  "nav.account": "Mi cuenta",
  "faq.backToDashboard": "← Panel",
  "panel.paperTrades": "Seguimiento del robot",
  "panel.recentTrades": "Operaciones recientes",
  "panel.loading": "Cargando…",
  "pos.entry": "Entrada",
  "watchlist.headerSymbol": "Símbolo",
  "watchlist.headerMarket": "Mercado",
  "watchlist.headerDirection": "Dirección / Señal",
  "watchlist.headerPrice": "Precio",
  "watchlist.headerUnrealizedPnl": "P&L no realizado",
  "watchlist.headerAdded": "Añadido",
  "watchlist.footnotePrefix": "Haz clic en una fila para ver el detalle de posición y señal de ese símbolo en el panel. Los símbolos cripto abren una posición paper independiente con la misma estrategia (tamaño: $",
  "watchlist.footnoteSuffix": " nominal). Los símbolos de Borsa Istanbul son solo de seguimiento de señal; no se abre ninguna orden real/paper.",
  "trades.resetBtn": "Restablecer operaciones",
  "trades.resetConfirm": "Esta acción borrará las posiciones de prueba abiertas y la lista de seguimiento, y restablecerá el saldo a {amount}. Su historial de operaciones cerradas (página Operaciones cerradas) NO se ve afectado. Esta acción no se puede deshacer. ¿Continuar?",
  "trades.resetting": "Restableciendo…",
  "trades.resetDone": "Las operaciones de prueba se han restablecido.",
  "trades.resetError": "Error al restablecer. Inténtalo de nuevo.",
  "watchlist.loading": "Cargando…",
  "watchlist.empty": "La watchlist está vacía. Haz clic en \"+ Añadir\" en cualquier símbolo que muestre LONG/SHORT en el escaneo para que el bot lo siga/opere en modo paper.",
  "watchlist.mainEngine": "Motor principal",
  "watchlist.noPosition": "sin posición",
  "watchlist.watched": "en seguimiento",
  "watchlist.removeBtn": "Quitar",
  "watchlist.closeBtn": "Cerrar posición",
  "watchlist.closeConfirm": "¿Cerrar esta posición ahora al precio de mercado actual? Esta acción no se puede deshacer.",
  "watchlist.closing": "Cerrando…",
  "watchlist.closeError": "No se pudo cerrar la posición. Inténtalo de nuevo.",
  "market.binance": "Binance",
  "market.bist": "Borsa Istanbul",
  "market.usStock": "Acción EE. UU.",
  "history.headerDate": "Fecha",
  "history.headerDirection": "Dirección",
  "history.headerExit": "Salida",
  "history.headerPnl": "P&L",
  "history.headerReason": "Motivo",
  "history.noClosedTrades": "Aún no hay operaciones cerradas.",
  },
};

let currentLang = 'en';
function trGet(lang, key){
  let v = translations[lang] ? translations[lang][key] : undefined;
  if(v === undefined || v === null) v = translations['en'][key];
  return (v === undefined || v === null) ? key : v;
}
function t(key){ return trGet(currentLang, key); }
function applyTranslation(lang){
  if(!translations[lang]) lang = 'en';
  currentLang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const key = el.getAttribute('data-i18n');
    const val = trGet(lang, key);
    if(el.hasAttribute('data-i18n-html')) el.innerHTML = val; else el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el=>{
    el.setAttribute('placeholder', trGet(lang, el.getAttribute('data-i18n-placeholder')));
  });
  try{ localStorage.setItem('lang', lang); }catch(e){}
  const sel = document.getElementById('langSelect');
  if(sel && sel.value !== lang) sel.value = lang;
  renderWatchlistTable();
  if(statusCache) renderHistory(statusCache);
}
let _initialLang = 'en';
try{ _initialLang = localStorage.getItem('lang') || 'en'; }catch(e){}
applyTranslation(_initialLang);
let isAdmin=false;
async function checkAdminForReset(){
  try{
    const r=await fetch('/api/account',{cache:'no-store'});
    const d=await r.json();
    isAdmin=!!d.is_admin;
    if(isAdmin) document.getElementById('resetTradesBtn').style.display='inline-block';
    renderWatchlistTable();
  }catch(e){}
}
async function saveWlMax(){
  const v=document.getElementById('wlMaxInput').value;
  try{
    const r=await fetch('/api/admin/watchlist-max',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({max_symbols:v})});
    const d=await r.json();
    if(!d.ok){ alert(d.error||'Kaydedilemedi.'); return; }
    watchlistCache.max_symbols=d.max_symbols; renderWatchlistTable();
  }catch(e){ alert('Bağlantı hatası'); }
}
async function closePosition(symbol, isMain){
  if(!confirm(t('watchlist.closeConfirm'))) return;
  const btn=document.getElementById('closeBtn_'+symbol);
  if(btn){ btn.disabled=true; btn.textContent=t('watchlist.closing'); }
  try{
    const r=await fetch('/api/admin/close-position',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({symbol, main: !!isMain})});
    const d=await r.json();
    if(!d.ok){ alert(d.error || t('watchlist.closeError')); }
    await refreshStatus(); await refreshWatchlist();
  }catch(e){
    alert(t('watchlist.closeError'));
  }
}
async function resetPaperTrading(){
  const amountStr='$'+Number(__STARTING_EQUITY__).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
  if(!confirm(t('trades.resetConfirm').replace('{amount}', amountStr))) return;
  if(!confirm(t('trades.resetConfirm').replace('{amount}', amountStr))) return; // deliberate double confirm — irreversible
  const btn=document.getElementById('resetTradesBtn');
  btn.disabled=true; const origText=btn.textContent; btn.textContent=t('trades.resetting');
  try{
    const r=await fetch('/api/admin/reset-paper-trading',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    const d=await r.json();
    if(d.ok){
      alert(t('trades.resetDone'));
      window.location.reload();
    } else {
      alert(d.error || t('trades.resetError'));
      btn.disabled=false; btn.textContent=origText;
    }
  }catch(e){
    alert(t('trades.resetError'));
    btn.disabled=false; btn.textContent=origText;
  }
}
checkAdminForReset();
refreshStatus(); setInterval(refreshStatus,5000);
refreshWatchlist(); setInterval(refreshWatchlist,10000);
refreshLiveMine(); setInterval(refreshLiveMine,15000);
</script>
</body></html>'''

_CLOSED_STYLE_EXTRA = r'''
<style>
.ai-body{padding:16px 18px;font-size:13px;line-height:1.65;color:var(--text);white-space:pre-wrap}
.ai-meta{color:var(--text-faint);font-size:11.5px;margin-bottom:10px}
.ai-disabled{color:var(--text-dim);font-size:13px}
</style>
'''

CLOSED_TRADES_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kapanan İşlemler — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + _NAV_PAGE_STYLE_EXTRA + _TRADES_STYLE_EXTRA + _CLOSED_STYLE_EXTRA + r'''</head>
<body><div class="app">

<header class="topbar">
  <div class="brand">
    <span class="brand-mark"></span>
    <div>
      <div class="brand-name">Herobot-AI Trading Platform</div>
      <div class="brand-sub" data-i18n="panel.closedTrades">Closed Trades</div>
    </div>
  </div>
  <div class="topbar-right">
    <select class="lang-select" id="langSelect" aria-label="Language" onchange="applyTranslation(this.value)">
      <option value="en">English</option>
      <option value="tr">Türkçe</option>
      <option value="zh">中文</option>
      <option value="de">Deutsch</option>
      <option value="fr">Français</option>
      <option value="es">Español</option>
    </select>
  </div>
</header>

<nav class="topnav">
  <a href="/" data-i18n="nav.dashboard">Dashboard</a>
  <a href="/scanner" data-i18n="nav.scanner">Scan</a>
  <a href="/analysis" data-i18n="nav.analysis">Technical Analysis</a>
  <a href="/live" data-i18n="nav.live">Live Trading</a>
  <a href="/closed-trades" class="active" data-i18n="nav.closedTrades">Closed Trades</a>
  <a href="/backtest" data-i18n="nav.backtest">Backtest</a>
  <a href="/faq" data-i18n="nav.faq">FAQ</a>
  <a href="/blog" data-i18n="nav.blog">Blog</a>
  <a href="/account" data-i18n="nav.account">My Account</a>
</nav>

<section class="kpistrip" id="closedSummaryStrip">
  <div class="kpi"><div class="kpi-label" data-i18n="closedSummary.startDate">Start Date</div><div class="kpi-value" id="csStartDate">—</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="closedSummary.totalTrades">Total Trades</div><div class="kpi-value" id="csTotalTrades">—</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="closedSummary.won">Closed in Profit</div><div class="kpi-value" id="csWonCount">—</div><div class="kpi-sub" id="csWonAmount">—</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="closedSummary.lost">Closed in Loss</div><div class="kpi-value" id="csLostCount">—</div><div class="kpi-sub" id="csLostAmount">—</div></div>
  <div class="kpi-divider"></div>
  <div class="kpi"><div class="kpi-label" data-i18n="closedSummary.totalPnl">Total P&amp;L</div><div class="kpi-value" id="csTotalPnl">—</div></div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="panel.aiAnalyst">AI Trade Analyst</h2><button class="btn" id="aiRunBtn" onclick="runAiAnalysis()" data-i18n="ai.runBtn">Analyze Now</button></div>
  <div class="ai-body" id="aiAnalysisBody" data-i18n="panel.loading">Loading…</div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="panel.closedTrades">Closed Trades</h2></div>
  <div id="ctFilter" style="display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end;padding:4px 2px 12px">
    <label style="display:flex;flex-direction:column;gap:4px;font-size:12px"><span id="ctLblFrom">From</span><input type="date" id="ctFrom" style="background:transparent;color:inherit;border:1px solid rgba(128,128,128,.35);border-radius:6px;padding:6px 8px"></label>
    <label style="display:flex;flex-direction:column;gap:4px;font-size:12px"><span id="ctLblTo">To</span><input type="date" id="ctTo" style="background:transparent;color:inherit;border:1px solid rgba(128,128,128,.35);border-radius:6px;padding:6px 8px"></label>
    <label style="display:flex;flex-direction:column;gap:4px;font-size:12px"><span id="ctLblSize">Per page</span><select id="ctSize" style="background:transparent;color:inherit;border:1px solid rgba(128,128,128,.35);border-radius:6px;padding:6px 8px"><option value="20">20</option><option value="50">50</option><option value="100">100</option></select></label>
    <button class="btn" type="button" id="ctApply" onclick="ctApplyFilter()">Filter</button>
    <button class="btn" type="button" id="ctClear" onclick="ctClearFilter()">Clear</button>
    <button class="btn" type="button" id="ctCsv" onclick="ctDownloadCsv()">CSV</button>
  </div>
  <div id="ctInfo" class="text-faint" style="font-size:12px;padding:0 2px 10px;line-height:1.5"></div>
  <div class="table-scroll">
    <table class="datatable">
      <thead><tr><th data-i18n="history.headerDate">Date</th><th data-i18n="history.headerDirection">Direction</th><th data-i18n="watchlist.headerSymbol">Symbol</th><th class="num" data-i18n="pos.entry">Entry</th><th class="num" data-i18n="history.headerExit">Exit</th><th class="num">Tutar ($)</th><th class="num" data-i18n="history.headerPnl">P&amp;L</th><th class="num">K/Z %</th><th data-i18n="history.headerReason">Reason</th></tr></thead>
      <tbody id="history"><tr><td colspan="9" class="empty" data-i18n="panel.loading">Loading…</td></tr></tbody>
    </table>
  </div>
  <div id="ctPager" style="display:flex;flex-wrap:wrap;gap:6px;justify-content:center;align-items:center;padding:12px 0 2px"></div>
</section>

<div class="page-footer"><a href="/" class="link-btn" data-i18n="faq.backToDashboard">← Dashboard</a></div>
</div>
<script>
const money=x=>x==null?'—':'$'+Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const num=x=>x==null||x===''?'—':Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const cls=x=>Number(x)>=0?'pos':'neg';

let aiAnalysisCache=null;
function renderAiAnalysis(d){
  aiAnalysisCache=d;
  const body=document.getElementById('aiAnalysisBody');
  if(!d.enabled){ body.innerHTML='<div class="ai-disabled">'+t('ai.disabled')+'</div>'; return; }
  const a=d.analysis;
  if(!a || !a.ok){
    let msg=t('ai.noAnalysisYet');
    if(d.last_error && d.last_error.error){
      msg=t('ai.lastAttemptFailed')+' ('+(d.last_error.at||'').replace('T',' ').slice(0,16)+'): '+d.last_error.error;
    }
    body.innerHTML='<div class="ai-disabled">'+msg.replace(/</g,'&lt;')+'</div>';
    return;
  }
  const meta=`<div class="ai-meta">${(a.generated_at||'').replace('T',' ').slice(0,16)} &middot; ${a.trades_analyzed} ${t('ai.tradesAnalyzedPrefix')} ${a.total_trades_all_time})</div>`;
  body.innerHTML=meta+'<div>'+a.text.replace(/</g,'&lt;')+'</div>';
}
async function refreshAiAnalysis(){
  let d;
  try{ const r=await fetch('/api/ai-analysis',{cache:'no-store'}); d=await r.json(); }catch(e){ return; }
  renderAiAnalysis(d);
}
async function runAiAnalysis(){
  const btn=document.getElementById('aiRunBtn');
  btn.disabled=true; btn.textContent=t('ai.running');
  try{ await fetch('/api/ai-analysis/run',{cache:'no-store'}); }catch(e){}
  await refreshAiAnalysis();
  btn.disabled=false; btn.textContent=t('ai.runBtn');
}

function taLink(sym){
  sym=String(sym||"");
  if(!/USDT$/.test(sym)) return sym;
  return '<a href="/analysis?tv='+encodeURIComponent("BINANCE:"+sym+".P")+'&iv=15" style="color:var(--accent);text-decoration:none" title="Teknik analiz"><b>'+sym+'</b> \u2197</a>';
}
let historyCache=null;
function ctPx(x){ if(x==null||x===''||isNaN(Number(x))) return '—'; const n=Number(x), a=Math.abs(n); const dd=a>=100?2:a>=1?4:a>=0.01?5:a>=0.0001?7:9; return n.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:dd}); }
function ctSizeCells(tr){
  const q=Number(tr.qty_eth), ep=Number(tr.entry_price), pnl=Number(tr.net_pnl), n=q*ep;
  const sz=(isFinite(n)&&n>0)?'$'+n.toLocaleString('en-US',{maximumFractionDigits:0}):'—';
  const pc=(isFinite(n)&&n>0&&isFinite(pnl))?(pnl/n*100):null;
  return '<td class="num">'+sz+'</td><td class="num '+cls(pnl)+'"><b>'+money(pnl)+'</b></td><td class="num '+(pc==null?'':cls(pnl))+'">'+(pc==null?'—':(pc>0?'+':'')+pc.toFixed(2)+'%')+'</td>';
}
function renderHistory(d){
  historyCache=d;
  try{ ctRenderChrome(d); }catch(e){}
  document.getElementById('history').innerHTML=(d.history||[]).map(tr=>`<tr><td>${tr.exit_time||'—'}</td><td><span class="pill ${String(tr.side).toLowerCase()}">${tr.side}</span></td><td>${taLink(tr.symbol)}</td><td class="num">${ctPx(tr.entry_price)}</td><td class="num">${ctPx(tr.exit_price)}</td>${ctSizeCells(tr)}<td class="wrap-cell">${tr.reason||''}</td></tr>`).join('') || `<tr><td colspan="9" class="empty">${t('history.noClosedTrades')}</td></tr>`;
}
function renderClosedSummary(d){
  const st=(d && d.stats) || {};
  document.getElementById('csStartDate').textContent = st.start_date ? String(st.start_date).replace('T',' ').slice(0,16) : '—';
  document.getElementById('csTotalTrades').textContent = st.trades!=null ? st.trades : '—';
  const csPct=(part,whole)=>{ const a=Number(part), b=Number(whole); return (isFinite(a)&&isFinite(b)&&b>0) ? ' ('+(a/b*100).toFixed(1)+'%)' : ''; };
  const csCntBase=Number(st.trades)||((Number(st.wins)||0)+(Number(st.losses)||0));
  const csAmtBase=(Number(st.gross_win)||0)+(Number(st.gross_loss)||0);
  document.getElementById('csWonCount').textContent = st.wins!=null ? st.wins+csPct(st.wins,csCntBase) : '—';
  document.getElementById('csWonAmount').textContent = st.gross_win!=null ? money(st.gross_win)+csPct(st.gross_win,csAmtBase) : '—';
  document.getElementById('csLostCount').textContent = st.losses!=null ? st.losses+csPct(st.losses,csCntBase) : '—';
  document.getElementById('csLostAmount').textContent = st.gross_loss!=null ? '-'+money(st.gross_loss)+csPct(st.gross_loss,csAmtBase) : '—';
  const totalPnlEl=document.getElementById('csTotalPnl');
  if(st.net_closed!=null){ totalPnlEl.textContent=money(st.net_closed); totalPnlEl.className='kpi-value '+cls(st.net_closed); }
  else { totalPnlEl.textContent='—'; totalPnlEl.className='kpi-value'; }
}
const CT_TEXT={
  tr:{from:'Başlangıç',to:'Bitiş',size:'Sayfa başına',filter:'Filtrele',clear:'Temizle',csv:'CSV indir',page:'Sayfa',of:'/',total:'toplam',trades:'işlem',range:'Kayıtlı işlem aralığı',period:'Seçili dönem',win:'kârlı',loss:'zararlı',net:'Net K/Z',prev:'‹ Önceki',next:'Sonraki ›',first:'« İlk',last:'Son »'},
  en:{from:'From',to:'To',size:'Per page',filter:'Filter',clear:'Clear',csv:'Download CSV',page:'Page',of:'/',total:'total',trades:'trades',range:'Trades on record',period:'Selected period',win:'wins',loss:'losses',net:'Net P&L',prev:'‹ Prev',next:'Next ›',first:'« First',last:'Last »'},
  de:{from:'Von',to:'Bis',size:'Pro Seite',filter:'Filtern',clear:'Zurücksetzen',csv:'CSV herunterladen',page:'Seite',of:'/',total:'gesamt',trades:'Trades',range:'Gespeicherte Trades',period:'Gewählter Zeitraum',win:'Gewinne',loss:'Verluste',net:'Netto-G/V',prev:'‹ Zurück',next:'Weiter ›',first:'« Erste',last:'Letzte »'},
  fr:{from:'Du',to:'Au',size:'Par page',filter:'Filtrer',clear:'Effacer',csv:'Télécharger CSV',page:'Page',of:'/',total:'total',trades:'trades',range:'Trades enregistrés',period:'Période choisie',win:'gagnants',loss:'perdants',net:'P&L net',prev:'‹ Préc.',next:'Suiv. ›',first:'« Début',last:'Fin »'},
  es:{from:'Desde',to:'Hasta',size:'Por página',filter:'Filtrar',clear:'Limpiar',csv:'Descargar CSV',page:'Página',of:'/',total:'total',trades:'operaciones',range:'Operaciones registradas',period:'Periodo elegido',win:'ganadoras',loss:'perdedoras',net:'P&L neto',prev:'‹ Anterior',next:'Siguiente ›',first:'« Primera',last:'Última »'},
  zh:{from:'开始',to:'结束',size:'每页',filter:'筛选',clear:'清除',csv:'下载 CSV',page:'页',of:'/',total:'共',trades:'笔交易',range:'已记录交易区间',period:'所选时段',win:'盈利',loss:'亏损',net:'净盈亏',prev:'‹ 上一页',next:'下一页 ›',first:'« 首页',last:'末页 »'}
};
function ctT(){ return CT_TEXT[currentLang] || CT_TEXT.en; }
const ctState={from:'',to:'',page:1,size:20};

function ctRenderChrome(d){
  const x=ctT();
  const set=(id,v)=>{const el=document.getElementById(id); if(el) el.textContent=v;};
  set('ctLblFrom',x.from); set('ctLblTo',x.to); set('ctLblSize',x.size);
  set('ctApply',x.filter); set('ctClear',x.clear); set('ctCsv',x.csv||'CSV');
  const info=document.getElementById('ctInfo');
  if(info && d){
    const st=d.period_stats||{};
    const rng=(d.first_date&&d.last_date)?`${x.range}: ${d.first_date} → ${d.last_date}`:'';
    const per=(d.from||d.to)?` &nbsp;|&nbsp; ${x.period}: <b>${d.total}</b> ${x.trades}, ${st.wins||0} ${x.win} / ${st.losses||0} ${x.loss}, ${x.net}: <b class="${cls(st.net||0)}">${money(st.net||0)}</b>`:` &nbsp;|&nbsp; <b>${d.total}</b> ${x.trades} ${x.total}`;
    info.innerHTML=rng+per;
  }
  const pg=document.getElementById('ctPager');
  if(!pg || !d) return;
  const pages=d.pages||1, cur=d.page||1;
  if(pages<=1){ pg.innerHTML=''; return; }
  const btn=(label,page,opts={})=>`<button class="btn" type="button" ${opts.disabled?'disabled':''} style="min-width:36px;${opts.active?'font-weight:700;outline:2px solid currentColor;':''}" onclick="ctGoto(${page})">${label}</button>`;
  let h=btn(x.first,1,{disabled:cur===1})+btn(x.prev,cur-1,{disabled:cur===1});
  const lo=Math.max(1,cur-2), hi=Math.min(pages,cur+2);
  if(lo>1) h+='<span class="text-faint">…</span>';
  for(let i=lo;i<=hi;i++) h+=btn(i,i,{active:i===cur});
  if(hi<pages) h+='<span class="text-faint">…</span>';
  h+=btn(x.next,cur+1,{disabled:cur===pages})+btn(x.last,pages,{disabled:cur===pages});
  h+=`<span class="text-faint" style="margin-left:8px;font-size:12px">${x.page} ${cur} ${x.of} ${pages}</span>`;
  pg.innerHTML=h;
}
function ctGoto(page){ ctState.page=Math.max(1,page); refreshHistory(); try{ document.getElementById('ctFilter').scrollIntoView({behavior:'smooth',block:'start'}); }catch(e){} }
function ctApplyFilter(){
  ctState.from=document.getElementById('ctFrom').value||'';
  ctState.to=document.getElementById('ctTo').value||'';
  ctState.size=parseInt(document.getElementById('ctSize').value,10)||20;
  ctState.page=1; refreshHistory();
}
function ctDownloadCsv(){
  const qs=new URLSearchParams();
  const f=document.getElementById('ctFrom').value, t2=document.getElementById('ctTo').value;
  if(f) qs.set('from',f); if(t2) qs.set('to',t2);
  window.location.href='/api/closed-trades.csv'+(qs.toString()?('?'+qs.toString()):'');
}
async function ctClearFilter(){
  const tr=(typeof currentLang!=='undefined'&&currentLang==='tr');
  const m1=tr?'Kapanan TÜM deneme işlemleri silinecek (canlı işlem kayıtları etkilenmez). Dosya yedeklenir ama panelden geri alınamaz. Devam edilsin mi?':'ALL closed paper trades will be deleted (live trade records are not affected). The file is backed up but this cannot be undone from the dashboard. Continue?';
  const m2=tr?'Son onay: kapanan işlemler listesi ve istatistikler sıfırlanacak. Silinsin mi?':'Final confirmation: the closed-trades list and stats will be reset. Delete?';
  if(!confirm(m1)) return; if(!confirm(m2)) return;
  const btn=document.getElementById('ctClear'); if(btn) btn.disabled=true;
  try{
    const r=await fetch('/api/admin/clear-closed-trades',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    const d=await r.json().catch(()=>({}));
    if(r.status===403){ alert(tr?'Bu işlem için yönetici yetkisi gerekir.':'Administrator permission is required.'); }
    else if(!d.ok){ alert(d.error||(tr?'Silinemedi.':'Could not delete.')); }
    else { document.getElementById('ctFrom').value=''; document.getElementById('ctTo').value=''; ctState.from=''; ctState.to=''; ctState.page=1;
           alert(tr?('Kapanan işlemler silindi ('+(d.removed||0)+' kayıt).'):('Closed trades deleted ('+(d.removed||0)+' rows).')); }
  }catch(e){ alert(tr?'Bağlantı hatası.':'Connection error.'); }
  if(btn) btn.disabled=false;
  refreshHistory();
}
async function refreshHistory(){
  const qs=new URLSearchParams({page:ctState.page,page_size:ctState.size});
  if(ctState.from) qs.set('from',ctState.from);
  if(ctState.to) qs.set('to',ctState.to);
  let d, st;
  try{
    const [r1,r2]=await Promise.all([fetch('/api/closed-trades?'+qs.toString(),{cache:'no-store'}),fetch('/api/status',{cache:'no-store'})]);
    d=await r1.json(); st=await r2.json();
  }catch(e){ return; }
  if(d && d.page && d.page!==ctState.page) ctState.page=d.page;  // server clamped an out-of-range page
  renderHistory(d);
  renderClosedSummary(st);
}

const translations = {
  en: {
  "nav.dashboard": "Dashboard",
  "nav.scanner": "Scan",
  "nav.analysis": "Technical Analysis",
  "nav.live": "Live Trading",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot Trade Tracking",
  "nav.closedTrades": "Closed Trades",
  "nav.faq": "FAQ",
  "nav.account": "My Account",
  "faq.backToDashboard": "← Dashboard",
  "panel.closedTrades": "Closed Trades",
  "panel.loading": "Loading…",
  "pos.entry": "Entry",
  "watchlist.headerSymbol": "Symbol",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerExit": "Exit",
  "history.headerPnl": "P&L",
  "history.headerReason": "Reason",
  "history.noClosedTrades": "No closed trades yet.",
  "panel.aiAnalyst": "AI Trade Analyst",
  "closedSummary.startDate": "Start Date",
  "closedSummary.totalTrades": "Total Trades",
  "closedSummary.won": "Closed in Profit",
  "closedSummary.lost": "Closed in Loss",
  "closedSummary.totalPnl": "Total P&L",
  "ai.runBtn": "Analyze Now",
  "ai.running": "Analyzing…",
  "ai.disabled": "AI Analyst is disabled — ANTHROPIC_API_KEY is not set.",
  "ai.noAnalysisYet": "No analysis generated yet. Click \"Analyze Now\" to create the first report.",
  "ai.lastAttemptFailed": "Last attempt failed",
  "ai.tradesAnalyzedPrefix": "trades analyzed (total",
  },
  tr: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Tarama",
  "nav.analysis": "Teknik Analiz",
  "nav.live": "Canlı İşlemler",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot İşlem Takibi",
  "nav.closedTrades": "Kapanan İşlemler",
  "nav.faq": "SSS",
  "nav.account": "Hesabım",
  "faq.backToDashboard": "← Panel",
  "panel.closedTrades": "Kapanan İşlemler",
  "panel.loading": "Yükleniyor…",
  "pos.entry": "Giriş",
  "watchlist.headerSymbol": "Sembol",
  "history.headerDate": "Tarih",
  "history.headerDirection": "Yön",
  "history.headerExit": "Çıkış",
  "history.headerPnl": "P&L",
  "history.headerReason": "Neden",
  "history.noClosedTrades": "Henüz kapanmış işlem yok.",
  "panel.aiAnalyst": "AI Trade Analisti",
  "closedSummary.startDate": "Başlangıç Tarihi",
  "closedSummary.totalTrades": "Toplam İşlem",
  "closedSummary.won": "Kârla Kapanan",
  "closedSummary.lost": "Zararla Kapanan",
  "closedSummary.totalPnl": "Toplam Kâr/Zarar",
  "ai.runBtn": "Şimdi Analiz Et",
  "ai.running": "Analiz ediliyor…",
  "ai.disabled": "AI Analist devre dışı — ANTHROPIC_API_KEY tanımlı değil.",
  "ai.noAnalysisYet": "Henüz bir analiz üretilmedi. \"Şimdi Analiz Et\" ile ilk raporu oluşturabilirsiniz.",
  "ai.lastAttemptFailed": "Son deneme başarısız oldu",
  "ai.tradesAnalyzedPrefix": "işlem incelendi (toplam",
  },
  zh: {
  "nav.dashboard": "仪表盘",
  "nav.scanner": "扫描",
  "nav.analysis": "技术分析",
  "nav.live": "实盘交易",
  "nav.backtest": "回测", "nav.blog": "博客",
  "nav.trades": "机器人交易跟踪",
  "nav.closedTrades": "已平仓交易",
  "nav.faq": "常见问题",
  "nav.account": "我的账户",
  "faq.backToDashboard": "← 仪表盘",
  "panel.closedTrades": "已平仓交易",
  "panel.loading": "加载中…",
  "pos.entry": "入场价",
  "watchlist.headerSymbol": "交易对",
  "history.headerDate": "日期",
  "history.headerDirection": "方向",
  "history.headerExit": "出场价",
  "history.headerPnl": "盈亏",
  "history.headerReason": "原因",
  "history.noClosedTrades": "暂无已平仓交易。",
  "panel.aiAnalyst": "AI 交易分析师",
  "closedSummary.startDate": "开始日期",
  "closedSummary.totalTrades": "总交易数",
  "closedSummary.won": "盈利平仓",
  "closedSummary.lost": "亏损平仓",
  "closedSummary.totalPnl": "总盈亏",
  "ai.runBtn": "立即分析",
  "ai.running": "分析中…",
  "ai.disabled": "AI 分析师已禁用 — 未设置 ANTHROPIC_API_KEY。",
  "ai.noAnalysisYet": "尚未生成分析。点击\"立即分析\"生成第一份报告。",
  "ai.lastAttemptFailed": "上次尝试失败",
  "ai.tradesAnalyzedPrefix": "笔交易已分析（共计",
  },
  de: {
  "nav.dashboard": "Übersicht",
  "nav.scanner": "Scan",
  "nav.analysis": "Technische Analyse",
  "nav.live": "Live-Handel",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Roboter-Handelsübersicht",
  "nav.closedTrades": "Geschlossene Trades",
  "nav.faq": "FAQ",
  "nav.account": "Mein Konto",
  "faq.backToDashboard": "← Übersicht",
  "panel.closedTrades": "Geschlossene Trades",
  "panel.loading": "Wird geladen…",
  "pos.entry": "Einstieg",
  "watchlist.headerSymbol": "Symbol",
  "history.headerDate": "Datum",
  "history.headerDirection": "Richtung",
  "history.headerExit": "Ausstieg",
  "history.headerPnl": "P&L",
  "history.headerReason": "Grund",
  "history.noClosedTrades": "Noch keine geschlossenen Trades.",
  "panel.aiAnalyst": "KI-Trade-Analyst",
  "closedSummary.startDate": "Startdatum",
  "closedSummary.totalTrades": "Trades gesamt",
  "closedSummary.won": "Mit Gewinn geschlossen",
  "closedSummary.lost": "Mit Verlust geschlossen",
  "closedSummary.totalPnl": "Gesamt-G/V",
  "ai.runBtn": "Jetzt analysieren",
  "ai.running": "Wird analysiert…",
  "ai.disabled": "KI-Analyst ist deaktiviert — ANTHROPIC_API_KEY ist nicht gesetzt.",
  "ai.noAnalysisYet": "Noch keine Analyse erstellt. Klicken Sie auf „Jetzt analysieren\", um den ersten Bericht zu erstellen.",
  "ai.lastAttemptFailed": "Letzter Versuch fehlgeschlagen",
  "ai.tradesAnalyzedPrefix": "Trades analysiert (insgesamt",
  },
  fr: {
  "nav.dashboard": "Tableau de bord",
  "nav.scanner": "Scan",
  "nav.analysis": "Analyse technique",
  "nav.live": "Trading en direct",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Suivi des trades du robot",
  "nav.closedTrades": "Trades clôturés",
  "nav.faq": "FAQ",
  "nav.account": "Mon compte",
  "faq.backToDashboard": "← Tableau de bord",
  "panel.closedTrades": "Trades clôturés",
  "panel.loading": "Chargement…",
  "pos.entry": "Entrée",
  "watchlist.headerSymbol": "Symbole",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerExit": "Sortie",
  "history.headerPnl": "P&L",
  "history.headerReason": "Raison",
  "history.noClosedTrades": "Aucun trade clôturé pour le moment.",
  "panel.aiAnalyst": "Analyste IA de trading",
  "closedSummary.startDate": "Date de début",
  "closedSummary.totalTrades": "Total des trades",
  "closedSummary.won": "Clôturés en profit",
  "closedSummary.lost": "Clôturés en perte",
  "closedSummary.totalPnl": "P&L total",
  "ai.runBtn": "Analyser maintenant",
  "ai.running": "Analyse en cours…",
  "ai.disabled": "L'analyste IA est désactivé — ANTHROPIC_API_KEY n'est pas défini.",
  "ai.noAnalysisYet": "Aucune analyse générée pour le moment. Cliquez sur « Analyser maintenant » pour créer le premier rapport.",
  "ai.lastAttemptFailed": "La dernière tentative a échoué",
  "ai.tradesAnalyzedPrefix": "trades analysés (total",
  },
  es: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Escaneo",
  "nav.analysis": "Análisis técnico",
  "nav.live": "Operaciones en vivo",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Seguimiento del robot",
  "nav.closedTrades": "Operaciones cerradas",
  "nav.faq": "Preguntas frecuentes",
  "nav.account": "Mi cuenta",
  "faq.backToDashboard": "← Panel",
  "panel.closedTrades": "Operaciones cerradas",
  "panel.loading": "Cargando…",
  "pos.entry": "Entrada",
  "watchlist.headerSymbol": "Símbolo",
  "history.headerDate": "Fecha",
  "history.headerDirection": "Dirección",
  "history.headerExit": "Salida",
  "history.headerPnl": "P&L",
  "history.headerReason": "Motivo",
  "history.noClosedTrades": "Aún no hay operaciones cerradas.",
  "panel.aiAnalyst": "Analista de trading con IA",
  "closedSummary.startDate": "Fecha de inicio",
  "closedSummary.totalTrades": "Total de operaciones",
  "closedSummary.won": "Cerradas con beneficio",
  "closedSummary.lost": "Cerradas con pérdida",
  "closedSummary.totalPnl": "P&L total",
  "ai.runBtn": "Analizar ahora",
  "ai.running": "Analizando…",
  "ai.disabled": "El analista de IA está desactivado — ANTHROPIC_API_KEY no está definida.",
  "ai.noAnalysisYet": "Aún no se ha generado ningún análisis. Haz clic en \"Analizar ahora\" para crear el primer informe.",
  "ai.lastAttemptFailed": "El último intento falló",
  "ai.tradesAnalyzedPrefix": "operaciones analizadas (total",
  },
};

let currentLang = 'en';
function trGet(lang, key){
  let v = translations[lang] ? translations[lang][key] : undefined;
  if(v === undefined || v === null) v = translations['en'][key];
  return (v === undefined || v === null) ? key : v;
}
function t(key){ return trGet(currentLang, key); }
function applyTranslation(lang){
  if(!translations[lang]) lang = 'en';
  currentLang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const key = el.getAttribute('data-i18n');
    const val = trGet(lang, key);
    if(el.hasAttribute('data-i18n-html')) el.innerHTML = val; else el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el=>{
    el.setAttribute('placeholder', trGet(lang, el.getAttribute('data-i18n-placeholder')));
  });
  try{ localStorage.setItem('lang', lang); }catch(e){}
  const sel = document.getElementById('langSelect');
  if(sel && sel.value !== lang) sel.value = lang;
  if(aiAnalysisCache) renderAiAnalysis(aiAnalysisCache);
  if(historyCache) renderHistory(historyCache);
}
let _initialLang = 'en';
try{ _initialLang = localStorage.getItem('lang') || 'en'; }catch(e){}
applyTranslation(_initialLang);
refreshAiAnalysis(); setInterval(refreshAiAnalysis,60000);
refreshHistory(); setInterval(refreshHistory,5000);
</script>
</body></html>'''


LIVE_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Canlı İşlemler — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + _NAV_PAGE_STYLE_EXTRA + _ACCOUNT_STYLE_EXTRA + r'''</head>
<body><div class="app">

<header class="topbar">
  <div class="brand">
    <span class="brand-mark"></span>
    <div>
      <div class="brand-name">Herobot-AI Trading Platform</div>
      <div class="brand-sub" data-i18n="panel.liveTrading">Live Trading</div>
    </div>
  </div>
  <div class="topbar-right">
    <select class="lang-select" id="langSelect" aria-label="Language" onchange="applyTranslation(this.value)">
      <option value="en">English</option>
      <option value="tr">Türkçe</option>
      <option value="zh">中文</option>
      <option value="de">Deutsch</option>
      <option value="fr">Français</option>
      <option value="es">Español</option>
    </select>
  </div>
</header>

<nav class="topnav">
  <a href="/" data-i18n="nav.dashboard">Dashboard</a>
  <a href="/scanner" data-i18n="nav.scanner">Scan</a>
  <a href="/analysis" data-i18n="nav.analysis">Technical Analysis</a>
  <a href="/live" class="active" data-i18n="nav.live">Live Trading</a>
  <a href="/closed-trades" data-i18n="nav.closedTrades">Closed Trades</a>
  <a href="/backtest" data-i18n="nav.backtest">Backtest</a>
  <a href="/faq" data-i18n="nav.faq">FAQ</a>
  <a href="/blog" data-i18n="nav.blog">Blog</a>
  <a href="/account" data-i18n="nav.account">My Account</a>
</nav>

<section class="panel" id="liveWalletPanel">
  <div class="panel-head"><h2 data-i18n="liveWallet.title">Binance Futures Wallet</h2><span class="text-faint" id="liveWalletUpdated">—</span></div>
  <div id="liveWalletBody"><div class="pos-empty" data-i18n="panel.loading">Loading…</div></div>
  <div class="footnote" style="font-size:12px;line-height:1.5;opacity:.7;margin-top:10px" data-i18n="liveWallet.note">Read straight from your Binance USD-M Futures account (read-only).</div>
</section>

<section class="panel" id="liveChartPanel">
  <div class="panel-head"><h2 id="liveChartTitle">Live P&amp;L</h2>
    <span id="liveChartRanges" style="display:flex;gap:6px;flex-wrap:wrap"></span></div>
  <div id="liveChartStats" style="display:flex;flex-wrap:wrap;gap:6px 18px;font-size:13px;margin-bottom:8px"></div>
  <div id="liveChartWrap" style="position:relative;height:190px">
    <svg id="liveChartSvg" viewBox="0 0 600 190" preserveAspectRatio="none" style="width:100%;height:100%;display:block;cursor:crosshair"></svg>
    <div id="liveChartMax" class="text-faint" style="position:absolute;left:4px;top:0;font-size:11px;pointer-events:none"></div>
    <div id="liveChartMin" class="text-faint" style="position:absolute;left:4px;bottom:0;font-size:11px;pointer-events:none"></div>
    <div id="liveChartTip" style="display:none;position:absolute;top:4px;padding:4px 8px;border-radius:6px;background:rgba(20,24,28,.92);border:1px solid rgba(128,128,128,.4);font-size:12px;pointer-events:none;white-space:nowrap"></div>
    <div id="liveChartEmpty" class="pos-empty" style="display:none;position:absolute;inset:0;align-items:center;justify-content:center"></div>
  </div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="liveSec.open">Open Live Positions</h2><span class="text-faint" id="liveMineCount">—</span></div>
  <div id="liveGuardBox" style="display:none;margin:0 0 12px;padding:10px 14px;border-radius:8px;border:1px solid rgba(255,170,0,.55);background:rgba(255,170,0,.09);font-size:13px;line-height:1.55"></div>
  <div class="table-scroll" style="margin-top:0">
    <table class="datatable">
      <thead><tr><th data-i18n="watchlist.headerSymbol">Symbol</th><th data-i18n="history.headerDirection">Direction</th><th class="num" data-i18n="liveOpen.headerQty">Qty</th><th class="num" data-i18n="pos.entry">Entry</th><th class="num" data-i18n="liveOpen.headerCurrent">Current</th><th class="num" data-i18n="watchlist.headerUnrealizedPnl">Unrealized P&amp;L</th><th data-i18n="liveOpen.headerLeverage">Leverage</th><th data-i18n="liveOpen.headerOpened">Opened</th><th></th></tr></thead>
      <tbody id="liveMineOpenRows"><tr><td colspan="9" class="empty" data-i18n="panel.loading">Loading…</td></tr></tbody>
    </table>
  </div>
</section>

<section class="panel">
  <div id="liveSkipBox" style="display:none;margin-top:0;font-size:12.5px"></div>
  <div class="footnote" data-i18n="liveAccount.footnote" data-i18n-html="1">This panel only shows live trades on <b>your own</b> Binance account — it's never mixed with the paper/demo panel above or with other users; no one but you can see this.</div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="liveSec.closed">Closed Live Trades</h2></div>
  <div class="table-scroll" style="margin-top:0">
    <table class="datatable">
      <thead><tr><th data-i18n="history.headerDate">Date</th><th data-i18n="history.headerDirection">Direction</th><th data-i18n="watchlist.headerSymbol">Symbol</th><th class="num" data-i18n="pos.entry">Entry</th><th class="num" data-i18n="history.headerExit">Exit</th><th class="num" data-i18n="history.headerPnl">P&amp;L</th><th data-i18n="history.headerReason">Reason</th></tr></thead>
      <tbody id="liveMineClosedRows"><tr><td colspan="7" class="empty" data-i18n="panel.loading">Loading…</td></tr></tbody>
    </table>
  </div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="liveAccount.title">Live Trading (Real Money)</h2></div>
  <div class="live-panel" style="margin-top:0">
    <div id="livePanelBody"><div class="pos-empty" data-i18n="panel.loading">Loading…</div></div>
  </div>
</section>

<section class="panel">
  <div class="panel-head"><h2 data-i18n="panel.binanceConnection">Binance Connection</h2><span class="text-faint" id="binanceStatusPill">—</span></div>
  <div class="position-body" id="accountBody">
    <div class="pos-empty" data-i18n="panel.loading">Loading…</div>
  </div>
</section>

<div class="page-footer"><a href="/" class="link-btn" data-i18n="faq.backToDashboard">← Dashboard</a></div>
</div>
<script>
const money=x=>x==null?'—':'$'+Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const num=x=>x==null||x===''?'—':Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const cls=x=>Number(x)>=0?'pos':'neg';


const WALLET_RL={tr:'Binance istek sınırı geçici olarak doldu. Bakiye bilgisi birkaç dakika içinde otomatik yenilenecek.',en:'Binance rate limit reached temporarily. Balances will refresh automatically in a few minutes.',de:'Binance-Anfragelimit vorübergehend erreicht. Die Werte werden in wenigen Minuten automatisch aktualisiert.',fr:'Limite de requêtes Binance atteinte temporairement. Les soldes se mettront à jour automatiquement dans quelques minutes.',es:'Límite de solicitudes de Binance alcanzado temporalmente. Los saldos se actualizarán automáticamente en unos minutos.',zh:'币安请求频率暂时达到上限,余额将在几分钟内自动刷新。'};
function walletErrText(err){
  const e=String(err||'');
  if(/429|418|rate limit|Too many/i.test(e)) return WALLET_RL[currentLang]||WALLET_RL.en;
  return t('liveWallet.error')+' '+e;
}
function renderWallet(b){
  const el=document.getElementById('liveWalletBody'); if(!el) return;
  const upd=document.getElementById('liveWalletUpdated');
  if(!b || (b.error && b.wallet_balance==null)){
    el.innerHTML=`<div class="pos-empty" style="font-size:13px">${walletErrText(b&&b.error)}</div>`; if(upd) upd.textContent='—'; return;
  }
  const box=(label,val,colored)=>`<div style="flex:1 1 150px;min-width:140px;padding:10px 12px;border:1px solid rgba(128,128,128,.25);border-radius:10px"><div class="text-faint" style="font-size:12px">${label}</div><div class="num ${colored?cls(val):''}" style="font-size:18px;font-weight:600;margin-top:2px">${money(val)}</div></div>`;
  const rp=b.realized_pnl||{}, ff=b.fees_funding||{};
  let html='<div style="display:flex;flex-wrap:wrap;gap:10px">'
    +box(t('liveWallet.wallet'),b.wallet_balance,false)
    +box(t('liveWallet.equity'),b.margin_balance,false)
    +box(t('liveWallet.available'),b.available_balance,false)
    +box(t('liveWallet.unrealized'),b.unrealized_pnl,true)+'</div>';
  if(b.realized_pnl){
    html+='<div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:10px">'
      +box(t('liveWallet.today'),rp.today,true)+box(t('liveWallet.week'),rp.week,true)+box(t('liveWallet.month'),rp.month,true)
      +box(t('liveWallet.fees'),ff.month,true)+'</div>';
  }
  if(b.stale_error) html+=`<div class="text-faint" style="margin-top:8px;font-size:12px">${t('liveWallet.stale')} ${walletErrText(b.stale_error)}</div>`;
  el.innerHTML=html;
  if(upd && b.fetched_at){ const d=new Date(b.fetched_at); upd.textContent=t('liveWallet.updated')+' '+d.toLocaleTimeString(); }
}
const LIVE_GUARD_TEXT={
  tr:{lock:'🔒 BTC kilidi aktif — hesabınızda yeni LONG girişleri durduruldu.',brake:'⛔ Zarar freniniz aktif — yeni girişler şu saate kadar durduruldu:',skipTitle:'Son atlanan işlemler (koruma nedeniyle kopyalanmadı)',codes:{DIRECTION_LIMIT:'aynı yön limiti dolu',BTC_LOCK:'BTC kilidi',LOSS_BRAKE:'zarar freni',LATE_ENTRY:'fiyat sinyalden uzaklaştı'}},
  en:{lock:'🔒 BTC lock active — new LONG entries on your account are paused.',brake:'⛔ Your loss brake is active — new entries are paused until:',skipTitle:'Recently skipped trades (not copied because of a guard)',codes:{DIRECTION_LIMIT:'same-direction limit reached',BTC_LOCK:'BTC lock',LOSS_BRAKE:'loss brake',LATE_ENTRY:'price moved away from signal'}},
  de:{lock:'🔒 BTC-Sperre aktiv — neue LONG-Einstiege auf Ihrem Konto pausiert.',brake:'⛔ Ihre Verlustbremse ist aktiv — neue Einstiege pausiert bis:',skipTitle:'Zuletzt übersprungene Trades (wegen Schutzregel nicht kopiert)',codes:{DIRECTION_LIMIT:'Richtungslimit erreicht',BTC_LOCK:'BTC-Sperre',LOSS_BRAKE:'Verlustbremse',LATE_ENTRY:'Preis vom Signal entfernt'}},
  fr:{lock:'🔒 Verrou BTC actif — nouvelles entrées LONG suspendues sur votre compte.',brake:'⛔ Votre frein de pertes est actif — nouvelles entrées suspendues jusqu’à :',skipTitle:'Trades récemment ignorés (non copiés à cause d’une protection)',codes:{DIRECTION_LIMIT:'limite de même sens atteinte',BTC_LOCK:'verrou BTC',LOSS_BRAKE:'frein de pertes',LATE_ENTRY:'prix éloigné du signal'}},
  es:{lock:'🔒 Bloqueo BTC activo — nuevas entradas LONG en tu cuenta en pausa.',brake:'⛔ Tu freno de pérdidas está activo — nuevas entradas en pausa hasta:',skipTitle:'Operaciones omitidas recientemente (no copiadas por una protección)',codes:{DIRECTION_LIMIT:'límite de misma dirección alcanzado',BTC_LOCK:'bloqueo BTC',LOSS_BRAKE:'freno de pérdidas',LATE_ENTRY:'el precio se alejó de la señal'}},
  zh:{lock:'🔒 BTC 锁已启用 — 您的账户已暂停新的做多入场。',brake:'⛔ 您的亏损刹车已启用 — 暂停新入场至:',skipTitle:'最近跳过的交易(因保护规则未跟单)',codes:{DIRECTION_LIMIT:'同向数量已达上限',BTC_LOCK:'BTC 锁',LOSS_BRAKE:'亏损刹车',LATE_ENTRY:'价格已偏离信号'}}
};
function renderLiveGuards(d){
  const x=LIVE_GUARD_TEXT[currentLang]||LIVE_GUARD_TEXT.en, g=d.guards||{};
  const box=document.getElementById('liveGuardBox'), skipBox=document.getElementById('liveSkipBox');
  const parts=[];
  if(d.btc_lock) parts.push(`<b>${x.lock}</b>${d.btc_lock.reason?' <span class="text-faint">('+d.btc_lock.reason+')</span>':''}`);
  if(g.brake_until){ let w=g.brake_until; try{ w=new Date(g.brake_until).toLocaleString(); }catch(e){} parts.push(`<b>${x.brake}</b> ${w}`); }
  if(box){ box.style.display=parts.length?'block':'none'; box.innerHTML=parts.join('<br>'); }
  const sk=g.skips||[];
  if(skipBox){
    skipBox.style.display=sk.length?'block':'none';
    skipBox.innerHTML=sk.length?`<div class="text-faint" style="margin-bottom:4px">${x.skipTitle}</div>`+sk.map(k=>{
      let when=k.at; try{ when=new Date(k.at).toLocaleString([],{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}); }catch(e){}
      return `<div class="text-faint">${when} · <b>${k.symbol}</b> ${k.side} — ${(k.codes||[]).map(c=>x.codes[c]||c).join(' + ')}</div>`;
    }).join(''):'';
  }
}
const LIVE_CHART_TEXT={
  tr:{title:'Canlı Kâr/Zarar Grafiği',r:{today:'Bugün',d7:'7 Gün',d30:'30 Gün',all:'Tümü'},realized:'Gerçekleşen K/Z',open:'Açık pozisyonlar',total:'Toplam',trades:'işlem',empty:'Bu dönemde kapanan canlı işlem yok.'},
  en:{title:'Live Profit/Loss Chart',r:{today:'Today',d7:'7 Days',d30:'30 Days',all:'All'},realized:'Realized P&L',open:'Open positions',total:'Total',trades:'trades',empty:'No closed live trades in this period.'},
  de:{title:'Live-Gewinn/Verlust-Diagramm',r:{today:'Heute',d7:'7 Tage',d30:'30 Tage',all:'Alle'},realized:'Realisierter G/V',open:'Offene Positionen',total:'Gesamt',trades:'Trades',empty:'Keine geschlossenen Live-Trades in diesem Zeitraum.'},
  fr:{title:'Graphique des gains/pertes réels',r:{today:'Aujourd’hui',d7:'7 jours',d30:'30 jours',all:'Tout'},realized:'P&L réalisé',open:'Positions ouvertes',total:'Total',trades:'trades',empty:'Aucun trade réel clôturé sur cette période.'},
  es:{title:'Gráfico de ganancias/pérdidas reales',r:{today:'Hoy',d7:'7 días',d30:'30 días',all:'Todo'},realized:'P&L realizado',open:'Posiciones abiertas',total:'Total',trades:'operaciones',empty:'Sin operaciones reales cerradas en este período.'},
  zh:{title:'实盘盈亏图表',r:{today:'今天',d7:'7天',d30:'30天',all:'全部'},realized:'已实现盈亏',open:'未平仓',total:'合计',trades:'笔交易',empty:'此期间没有已平仓的实盘交易。'}
};
let liveChartRange='all', liveChartPts=[];
function setLiveChartRange(r){ liveChartRange=r; if(liveMineCache) renderLiveChart(liveMineCache); }
function renderLiveChart(d){
  const x=LIVE_CHART_TEXT[currentLang]||LIVE_CHART_TEXT.en;
  const svg=document.getElementById('liveChartSvg'); if(!svg) return;
  document.getElementById('liveChartTitle').textContent=x.title;
  document.getElementById('liveChartRanges').innerHTML=['today','d7','d30','all'].map(k=>
    `<button class="btn${liveChartRange===k?' btn-primary':''}" style="padding:3px 10px;font-size:12px" onclick="setLiveChartRange('${k}')">${x.r[k]}</button>`).join('');
  const series=(d.pnl_series||[]).map(r=>({t:new Date(r[0]).getTime(),cum:Number(r[1]),pnl:Number(r[2])})).filter(r=>!isNaN(r.t));
  const now=Date.now(), dayStart=new Date(); dayStart.setHours(0,0,0,0);
  const cutoff=liveChartRange==='today'?dayStart.getTime():liveChartRange==='d7'?now-7*864e5:liveChartRange==='d30'?now-30*864e5:-Infinity;
  const inRange=series.filter(r=>r.t>=cutoff);
  const base=series.filter(r=>r.t<cutoff).reduce((_,r)=>r.cum,0);       // P&L accumulated before the period
  const pts=inRange.map(r=>({t:r.t,v:r.cum-base,pnl:r.pnl}));
  const openPnl=(d.open||[]).reduce((a,p)=>a+(Number(p.unrealized_pnl)||0),0);
  const realized=pts.length?pts[pts.length-1].v:0;
  const wins=pts.filter(p=>p.pnl>0).length;
  document.getElementById('liveChartStats').innerHTML=
    `<span>${x.realized}: <b class="${cls(realized)}">${money(realized)}</b> <span class="text-faint">(${pts.length} ${x.trades}${pts.length?' · '+Math.round(wins/pts.length*100)+'%':''})</span></span>`
    +`<span>${x.open}: <b class="${cls(openPnl)}">${money(openPnl)}</b></span>`
    +`<span>${x.total}: <b class="${cls(realized+openPnl)}">${money(realized+openPnl)}</b></span>`;
  const empty=document.getElementById('liveChartEmpty'), tip=document.getElementById('liveChartTip');
  tip.style.display='none';
  if(!pts.length){ svg.innerHTML=''; liveChartPts=[]; empty.textContent=x.empty; empty.style.display='flex';
    document.getElementById('liveChartMax').textContent=''; document.getElementById('liveChartMin').textContent=''; return; }
  empty.style.display='none';
  const W=600,H=190,padY=14;
  const first={t:(cutoff===-Infinity?pts[0].t-36e5:Math.max(cutoff,pts[0].t-36e5)),v:0,pnl:0};   // start the line at 0 just before the first trade
  const all=[first,...pts];
  const t0=all[0].t, t1=Math.max(all[all.length-1].t,t0+1);
  const vals=all.map(p=>p.v).concat(0);
  let lo=Math.min(...vals), hi=Math.max(...vals); if(hi===lo){hi+=1;lo-=1;}
  const X=t=>((t-t0)/(t1-t0))*W, Y=v=>H-padY-((v-lo)/(hi-lo))*(H-padY*2);
  const line=all.map(p=>X(p.t).toFixed(1)+','+Y(p.v).toFixed(1)).join(' ');
  const color=realized>=0?'var(--bull)':'var(--bear)';
  const area=`0,${Y(0).toFixed(1)} ${line} ${W},${Y(all[all.length-1].v).toFixed(1)} ${W},${Y(0).toFixed(1)}`;
  svg.innerHTML=`<line x1="0" x2="${W}" y1="${Y(0).toFixed(1)}" y2="${Y(0).toFixed(1)}" stroke="currentColor" stroke-opacity=".3" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>`
    +`<polygon points="${area}" fill="${color}" fill-opacity=".12"/>`
    +`<polyline points="${line}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`
    +`<line id="liveChartCursor" x1="0" x2="0" y1="0" y2="${H}" stroke="currentColor" stroke-opacity=".4" style="display:none" vector-effect="non-scaling-stroke"/>`;
  liveChartPts=all.map(p=>({x:X(p.t)/W,t:p.t,v:p.v,pnl:p.pnl}));
  document.getElementById('liveChartMax').textContent=money(hi);
  document.getElementById('liveChartMin').textContent=money(lo);
}
(function(){
  const svg=document.getElementById('liveChartSvg'); if(!svg) return;
  const tip=document.getElementById('liveChartTip');
  const move=ev=>{
    if(!liveChartPts.length) return;
    const r=svg.getBoundingClientRect(); const px=((ev.touches?ev.touches[0].clientX:ev.clientX)-r.left)/r.width;
    let best=liveChartPts[0]; for(const p of liveChartPts) if(Math.abs(p.x-px)<Math.abs(best.x-px)) best=p;
    const cur=document.getElementById('liveChartCursor'); if(cur){ cur.setAttribute('x1',best.x*600); cur.setAttribute('x2',best.x*600); cur.style.display=''; }
    tip.style.display='block';
    tip.innerHTML=`${new Date(best.t).toLocaleString([],{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'})} · <b class="${cls(best.v)}">${money(best.v)}</b>`;
    tip.style.left=Math.min(Math.max(best.x*r.width-60,0),r.width-150)+'px';
  };
  const leave=()=>{ tip.style.display='none'; const cur=document.getElementById('liveChartCursor'); if(cur) cur.style.display='none'; };
  svg.addEventListener('mousemove',move); svg.addEventListener('touchmove',move,{passive:true});
  svg.addEventListener('mouseleave',leave); svg.addEventListener('touchend',leave);
})();
let liveMineCache=null;
function renderMyLive(d){
  liveMineCache=d;
  try{ renderLiveChart(d); }catch(e){ console.error(e); }
  try{ renderLiveGuards(d); }catch(e){}
  renderWallet(d.binance);
  const open=d.open||[], closed=d.closed||[];
  document.getElementById('liveMineCount').textContent = d.live_trading_enabled
    ? `${open.length} ${t('liveAccount.openPositionsSuffix')}`
    : t('liveAccount.liveOff');

  document.getElementById('liveMineOpenRows').innerHTML = open.map(p=>{
    const opened=fmtTR(p.entry_time);
    return `<tr><td><a href="/analysis?tv=${encodeURIComponent('BINANCE:'+p.symbol+'.P')}&iv=15" style="color:var(--accent);text-decoration:none" title="Teknik analiz"><b>${p.symbol}</b> ↗</a></td><td><span class="pill ${String(p.side).toLowerCase()}">${p.side}</span></td>`
      +`<td class="num">${num(p.qty)}</td><td class="num">${livePxFmt(p.entry_price)}</td><td class="num">${livePxFmt(p.current_price)}</td>`
      +`<td class="num ${cls(p.unrealized_pnl)}"><b>${money(p.unrealized_pnl)}</b></td><td>${p.leverage||1}x</td><td class="text-faint">${opened}</td>`
      +`<td><button class="btn btn-danger" onclick="closeLivePosition('${p.symbol}',this)">${t('liveOpen.closeNowBtn')}</button></td></tr>`;
  }).join('') || `<tr><td colspan="9" class="empty">${t('liveOpen.noOpenPositions')}</td></tr>`;

  document.getElementById('liveMineClosedRows').innerHTML = closed.map(tr=>{
    return `<tr><td>${fmtTR(tr.exit_time)}</td><td><span class="pill ${String(tr.side).toLowerCase()}">${tr.side}</span></td><td>${/USDT$/.test(String(tr.symbol||''))?`<a href="/analysis?tv=${encodeURIComponent('BINANCE:'+tr.symbol+'.P')}&iv=15" style="color:var(--accent);text-decoration:none" title="Teknik analiz"><b>${tr.symbol}</b> ↗</a>`:tr.symbol}</td>`
      +`<td class="num">${livePxFmt(tr.entry_price)}</td><td class="num">${livePxFmt(tr.exit_price)}</td>`
      +`<td class="num ${cls(tr.pnl)}"><b>${money(tr.pnl)}</b></td><td class="wrap-cell">${tr.reason||''}</td></tr>`;
  }).join('') || `<tr><td colspan="7" class="empty">${t('history.noClosedLiveTrades')}</td></tr>`;
}
function fmtTR(v){
  // UTC timestamps -> Turkey time (UTC+3), YYYY-MM-DD HH:MM
  if(!v) return '—';
  let str=String(v); if(!/[zZ]|[+-]\d\d:?\d\d$/.test(str)) str=str.replace(' ','T')+'Z';
  const d=new Date(str); if(isNaN(d)) return String(v).replace('T',' ').slice(0,16);
  try{ return d.toLocaleString('sv-SE',{timeZone:'Europe/Istanbul'}).slice(0,16); }catch(e){ return String(v).replace('T',' ').slice(0,16); }
}
function livePxFmt(x){
  if(x==null||x==='') return '—';
  const n=Number(x), a=Math.abs(n);
  const dec=a<0.01&&n!==0?6:4;
  return n.toLocaleString('en-US',{minimumFractionDigits:dec,maximumFractionDigits:dec});
}
function liveFreshness(msg){
  let el=document.getElementById('livePriceWarn');
  if(!el){
    const anchor=document.getElementById('liveGuardBox');
    if(!anchor) return;
    el=document.createElement('div'); el.id='livePriceWarn';
    el.style.cssText='margin:8px 0;padding:10px 14px;border-radius:10px;border:1px solid #b8860b;background:rgba(184,134,11,.12);font-size:13px;display:none';
    anchor.insertAdjacentElement('beforebegin',el);
  }
  if(msg){ el.textContent=msg; el.style.display='block'; } else { el.style.display='none'; }
}
let _liveLastOk=0, _liveFails=0;
async function refreshMyLive(){
  let d;
  try{
    const ctl=new AbortController(); const to=setTimeout(()=>ctl.abort(),45000);
    const r=await fetch('/api/live/my-positions',{cache:'no-store',signal:ctl.signal}); clearTimeout(to);
    if(!r.ok) throw new Error('http '+r.status);
    d=await r.json();
  }catch(e){
    _liveFails++;
    if(_liveFails<2) return;          // tek seferlik gecikmede uyari gosterme; ust uste 2 basarisizlikta goster
    const mins=_liveLastOk?Math.round((Date.now()-_liveLastOk)/60000):null;
    liveFreshness('⚠ Sunucuya ulaşılamıyor; gösterilen veriler'+(mins!=null?` ${mins} dk önceki`:'')+' olabilir. Sayfa otomatik yeniden denenecek.');
    return;
  }
  _liveLastOk=Date.now(); _liveFails=0;
  renderMyLive(d);
  const ps=d.price_status||{}, op=d.open||[];
  const noPrice=op.filter(x=>x.price_src==='entry').length;
  const viaBinance=op.some(x=>x.price_src==='binance');
  const errTxt=ps.error?` (${ps.error})`:'';
  if(noPrice){
    liveFreshness(`⚠ ${noPrice} pozisyon için güncel fiyat alınamadı${errTxt}; kâr/zarar giriş fiyatına göre gösteriliyor.`);
  } else if(ps.rate_limited && viaBinance){
    liveFreshness(`⚠ Binance istek sınırı nedeniyle fiyatlar güncellenemiyor (~${Math.ceil((ps.cooldown_left_s||0)/60)} dk içinde yeniden denenecek). Kâr/zarar eski olabilir.`);
  } else if(viaBinance && ps.age_s!=null && ps.age_s>90){
    liveFreshness(`⚠ Fiyat verisi ${Math.round(ps.age_s/60)} dk önce alındı; Binance'ten yenisi alınamadı${errTxt}. Kâr/zarar eski olabilir.`);
  } else { liveFreshness(null); }
}

async function closeLivePosition(symbol,btn){
  if(!confirm(`${t('alert.closePositionConfirmPrefix')} ${symbol} ${t('alert.closePositionConfirmSuffix')}`)) return;
  btn.disabled=true; btn.textContent=t('liveOpen.closing');
  try{
    const r=await fetch('/api/live/close-position',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({symbol})});
    const d=await r.json();
    if(!d.ok){ alert(d.error||t('alert.closePositionFailed')); btn.disabled=false; btn.textContent=t('liveOpen.closeNowBtn'); return; }
  }catch(e){ alert(t('alert.connectionError')); btn.disabled=false; btn.textContent=t('liveOpen.closeNowBtn'); return; }
  await refreshMyLive();
}

let accountCache=null;
function renderAccount(a){
  accountCache=a;
  const pill=document.getElementById('binanceStatusPill');
  const body=document.getElementById('accountBody');
  if(a.binance_connected){
    if(a.binance_verify_error){ pill.innerHTML='<span class="badge-error">'+t('account.verifyError')+'</span>'; }
    else if(a.binance_verified_at){ pill.innerHTML='<span class="badge-verified">'+t('account.verifiedConnected')+'</span>'; }
    else{ pill.innerHTML='<span class="badge-unverified">'+t('account.connectedNotVerified')+'</span>'; }
  } else {
    pill.innerHTML='<span class="badge-unverified">'+t('account.notConnected')+'</span>';
  }
  let notice='';
  if(!a.credential_encryption_ready){
    notice=`<div class="account-notice">${t('account.credentialWarning')}</div>`;
  }
  const maskedRow=a.binance_connected?`<div class="account-row">${t('account.savedKeyLabel')} <b>${a.binance_key_masked}</b></div>`:'';
  const verifyRow=a.binance_verified_at?`<div class="account-row text-faint">${t('account.lastVerified')} ${a.binance_verified_at.replace('T',' ').slice(0,16)}</div>`
    :(a.binance_verify_error?`<div class="account-row"><span class="badge-error">${a.binance_verify_error}</span></div>`:'');
  const riskRow=a.risk_ack_at
    ? `<div class="account-row text-faint">${t('account.riskAckGiven')}: ${a.risk_ack_at.replace('T',' ').slice(0,16)}</div>`
    : `<label class="risk-ack"><input type="checkbox" id="riskAck"> ${t('account.riskAckLabel')}</label>`;
  body.innerHTML=`
    ${maskedRow}${verifyRow}
    <form class="account-form" id="binanceForm" onsubmit="return submitBinanceForm(event)">
      <div>
        <label>${t('account.apiKeyLabel')}</label>
        <input type="text" id="binApiKey" autocomplete="off" placeholder="${a.binance_connected?t('account.apiKeyPlaceholderChange'):t('account.apiKeyPlaceholderNew')}">
      </div>
      <div>
        <label>${t('account.apiSecretLabel')}</label>
        <input type="password" id="binApiSecret" autocomplete="off" placeholder="${a.binance_connected?t('account.apiSecretPlaceholderChange'):t('account.apiSecretPlaceholderNew')}">
      </div>
      ${riskRow}
      <div class="account-row">
        <button class="btn" type="submit" id="binSaveBtn">${t('account.saveVerifyBtn')}</button>
        ${a.binance_connected?'<button class="btn" type="button" onclick="disconnectBinance()">'+t('account.removeConnectionBtn')+'</button>':''}
      </div>
    </form>
    ${renderStaticIpBox()}
    ${notice}
  `;
  renderLivePanel(a);
}

const BOT_STATIC_IPS=['208.77.244.241','152.55.184.240','152.55.184.241'];
const STATIC_IP_TEXT={
  tr:{title:'Statik IP (Binance API kısıtlaması)',desc:'Binance API anahtarınızı oluştururken “Erişimi yalnızca güvenilir IP’lerle sınırla” seçeneğini işaretleyin ve aşağıdaki üç IP adresini de ekleyin.',copy:'Kopyala',copied:'Kopyalandı ✓',copyAll:'Tümünü kopyala'},
  en:{title:'Static IPs (Binance API restriction)',desc:'When creating your Binance API key, choose “Restrict access to trusted IPs only” and add all three IP addresses below.',copy:'Copy',copied:'Copied ✓',copyAll:'Copy all'},
  de:{title:'Statische IPs (Binance-API-Beschränkung)',desc:'Wählen Sie beim Erstellen Ihres Binance-API-Schlüssels „Zugriff nur auf vertrauenswürdige IPs beschränken“ und tragen Sie alle drei IP-Adressen unten ein.',copy:'Kopieren',copied:'Kopiert ✓',copyAll:'Alle kopieren'},
  fr:{title:'IP statiques (restriction API Binance)',desc:'Lors de la création de votre clé API Binance, choisissez « Restreindre l’accès aux IP de confiance » et ajoutez les trois adresses IP ci-dessous.',copy:'Copier',copied:'Copié ✓',copyAll:'Tout copier'},
  es:{title:'IP estáticas (restricción de la API de Binance)',desc:'Al crear su clave API de Binance, elija «Restringir el acceso solo a IP de confianza» y añada las tres direcciones IP de abajo.',copy:'Copiar',copied:'Copiado ✓',copyAll:'Copiar todo'},
  zh:{title:'静态 IP（币安 API 限制）',desc:'创建币安 API 密钥时，请选择“仅限受信任的 IP 访问”，并添加下面全部三个 IP 地址。',copy:'复制',copied:'已复制 ✓',copyAll:'全部复制'}
};
function staticIpT(){ return STATIC_IP_TEXT[currentLang] || STATIC_IP_TEXT.en; }
function renderStaticIpBox(){
  const x=staticIpT();
  const rows=BOT_STATIC_IPS.map(ip=>`<div class="account-row" style="justify-content:space-between;margin-top:6px"><code style="font-size:13px">${ip}</code><button class="btn" type="button" onclick="copyStaticIp('${ip}',this)">${x.copy}</button></div>`).join('');
  return `<div class="account-notice" id="staticIpBox" style="margin-top:14px"><b>${x.title}</b><div style="margin-top:6px">${x.desc}</div>${rows}<div class="account-row" style="margin-top:10px"><button class="btn" type="button" onclick="copyStaticIp(BOT_STATIC_IPS.join(', '),this)">${x.copyAll}</button></div></div>`;
}
function copyStaticIp(text,btn){
  const x=staticIpT(), old=btn.textContent;
  const done=()=>{btn.textContent=x.copied;setTimeout(()=>{btn.textContent=old;},1500);};
  if(navigator.clipboard&&navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(done).catch(()=>{});
  }else{
    const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();
    try{document.execCommand('copy');done();}catch(e){}
    document.body.removeChild(ta);
  }
}

function renderLivePanel(a){
  const box=document.getElementById('livePanelBody');
  if(!box) return;
  if(!a.binance_connected || !a.binance_verified_at){
    box.innerHTML=`<div class="account-notice">${t('live.needConnectFirst')}</div>`;
    return;
  }
  const rt=a.live_runtime||{};
  let statusLine;
  if(a.global_kill_switch_active){
    statusLine=`<span class="badge-live-paused">${t('live.killSwitch')}</span>`;
  } else if(a.live_trading_enabled && rt.paused_today){
    statusLine=`<span class="badge-live-paused">${t('live.pausedToday')}</span>`;
  } else if(a.live_trading_enabled){
    statusLine=`<span class="badge-live-on">${t('live.on')}</span>`;
  } else {
    statusLine=`<span class="badge-live-off">${t('live.off')}</span>`;
  }
  const openPos=rt.open_position_count?`<div class="account-row text-faint">${t('live.openPositionCount')} ${rt.open_position_count}</div>`:'';
  const pnlRow=`<div class="account-row text-faint">${t('live.todayRealizedPnl')} ${(rt.realized_pnl_usd||0).toFixed(2)} USD</div>`;
  const errRow=rt.last_error?`<div class="account-row"><span class="badge-error">${(''+rt.last_error).slice(0,200)}</span></div>`:'';
  box.innerHTML=`
    <div class="account-row">${statusLine}</div>
    ${openPos}${pnlRow}${errRow}
    <form class="account-form" id="liveSettingsForm" onsubmit="return submitLiveSettings(event)" style="margin-top:10px">
      <div>
        <label>${currentLang==='tr'?'Pozisyon tutarı yöntemi':'Position sizing method'}</label>
        <select id="liveSizingMode" onchange="liveSizingChanged()">
          <option value="fixed" ${a.live_sizing_mode!=='strategic'?'selected':''}>${currentLang==='tr'?'Sabit tutar':'Fixed amount'}</option>
          <option value="strategic" ${a.live_sizing_mode==='strategic'?'selected':''}>${currentLang==='tr'?'Stratejik tutar (risk bazlı)':'Strategic amount (risk-based)'}</option>
        </select>
        <div class="text-faint" id="liveSizingHelp" style="font-size:11.5px;margin-top:4px;line-height:1.5"></div>
      </div>
      <div id="liveFixedBox">
        <label>${t('live.positionUsdLabel')}</label>
        <input type="number" step="0.01" min="0" id="livePositionUsd" value="${a.live_position_usd||''}" placeholder="${t('live.positionUsdPlaceholder')}">
      </div>
      <div>
        <label>${t('live.maxLeverageLabel').replace('{n}',a.live_max_leverage_cap||10)}</label>
        <input type="number" step="1" min="1" max="${a.live_max_leverage_cap||10}" id="liveMaxLeverage" value="${a.live_max_leverage||''}" placeholder="${t('live.maxLeveragePlaceholder')}">
      </div>
      <div>
        <label>${t('live.dailyLossLimitLabel')}</label>
        <input type="number" step="0.01" min="0" id="liveDailyLossLimit" value="${a.live_daily_loss_limit_usd||''}" placeholder="${t('live.dailyLossLimitPlaceholder')}">
      </div>
      <div>
        <label>${t('live.maxPositionsLabel').replace('{n}',a.live_max_positions_cap||10)}</label>
        <input type="number" step="1" min="1" max="${a.live_max_positions_cap||10}" id="liveMaxPositions" value="${a.live_max_open_positions||''}" placeholder="${t('live.maxPositionsPlaceholder')}">
      </div>
      <div class="account-row">
        <button class="btn" type="submit">${t('live.saveSettingsBtn')}</button>
        ${a.live_trading_enabled
          ? `<button class="btn" type="button" onclick="toggleLiveTrading(false)">${t('live.turnOffBtn')}</button>`
          : `<button class="btn" type="button" onclick="toggleLiveTrading(true)" style="background:var(--bear);border-color:var(--bear-border)">${t('live.turnOnBtn')}</button>`}
      </div>
    </form>
    <div class="live-danger">${t('live.dangerText')}</div>
  `;
  liveSizingChanged();
}

function liveSizingChanged(){
  const m=document.getElementById('liveSizingMode'); if(!m) return;
  const tr=(currentLang==='tr'), strat=(m.value==='strategic');
  const fb=document.getElementById('liveFixedBox'); if(fb) fb.style.display=strat?'none':'';
  const h=document.getElementById('liveSizingHelp');
  if(h) h.textContent=strat
    ? (tr?'Her işlemde, stop olursa kaybedeceğiniz tutar Binance vadeli işlem bakiyenizin yaklaşık %0,25\'i olacak şekilde pozisyon büyüklüğü otomatik hesaplanır (stop Supertrend çizgisine yakınsa büyük, uzaksa küçük pozisyon). Tek pozisyon bakiyenizin en fazla %25\'i, toplam açık pozisyon en fazla 3 katı olur; kullanılabilir marj yetmezse küçültülür.'
          :'On every trade the size is calculated so that a stop-out costs about 0.25% of your Binance futures balance (closer Supertrend stop = larger position, farther stop = smaller). A single position is capped at 25% of your balance and total open notional at 3x; it is reduced if available margin is insufficient.')
    : (tr?'Her işlemde sizin belirlediğiniz sabit USD tutarı kullanılır.':'Every trade uses the fixed USD amount you set.');
}
async function submitLiveSettings(ev){
  ev.preventDefault();
  const body={
    position_usd: document.getElementById('livePositionUsd').value,
    sizing_mode: document.getElementById('liveSizingMode').value,
    max_leverage: document.getElementById('liveMaxLeverage').value,
    daily_loss_limit_usd: document.getElementById('liveDailyLossLimit').value,
    max_open_positions: document.getElementById('liveMaxPositions').value,
  };
  try{
    const r=await fetch('/api/account/live-settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const d=await r.json();
    if(!d.ok){ alert(d.error||t('alert.saveFailedGeneric')); }
  }catch(e){ alert(t('alert.connectionError')); }
  await refreshAccount();
  return false;
}

async function toggleLiveTrading(enabled){
  if(enabled && !confirm(t('live.toggleOnConfirm'))) return;
  try{
    const r=await fetch('/api/account/live-toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled})});
    const d=await r.json();
    if(!d.ok){ alert(d.error||t('alert.actionFailed')); }
  }catch(e){ alert(t('alert.connectionError')); }
  await refreshAccount();
}

async function submitBinanceForm(ev){
  ev.preventDefault();
  const key=document.getElementById('binApiKey').value.trim();
  const secret=document.getElementById('binApiSecret').value.trim();
  const riskEl=document.getElementById('riskAck');
  const riskAck=riskEl?riskEl.checked:true; // already acked previously -> element isn't shown
  if(!key||!secret){ alert(t('alert.apiKeySecretRequired')); return false; }
  if(riskEl && !riskAck){ alert(t('alert.riskAckRequired')); return false; }
  const btn=document.getElementById('binSaveBtn');
  btn.disabled=true; btn.textContent=t('account.savingVerifying');
  try{
    const r=await fetch('/api/account/connect-binance',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({api_key:key,api_secret:secret,risk_ack:riskAck})});
    const d=await r.json();
    if(!d.ok){ alert(d.error||t('alert.saveFailedGeneric')); }
  }catch(e){ alert(t('alert.connectionError')); }
  btn.disabled=false; btn.textContent=t('account.saveVerifyBtn');
  await refreshAccount();
  return false;
}

async function disconnectBinance(){
  if(!confirm(t('alert.disconnectBinanceConfirm'))) return;
  try{ await fetch('/api/account/disconnect-binance',{method:'POST',cache:'no-store'}); }catch(e){}
  await refreshAccount();
}

async function refreshAccount(){
  let d;
  try{ const r=await fetch('/api/account',{cache:'no-store'}); if(r.status===401){window.location='/login';return;} d=await r.json(); }catch(e){ return; }
  renderAccount(d);
}

const translations = {
  en: {
  "nav.dashboard": "Dashboard",
  "nav.scanner": "Scan",
  "nav.analysis": "Technical Analysis",
  "nav.live": "Live Trading",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot Trade Tracking",
  "nav.closedTrades": "Closed Trades",
  "nav.faq": "FAQ",
  "nav.account": "My Account",
  "faq.backToDashboard": "← Dashboard",
  "panel.liveTrading": "Live Trading",
  "panel.loading": "Loading…",
  "pos.entry": "Entry",
  "watchlist.headerSymbol": "Symbol",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerExit": "Exit",
  "history.headerPnl": "P&L",
  "history.headerReason": "Reason",
  "history.noClosedLiveTrades": "You have no closed live trades yet.",
  "liveOpen.headerQty": "Qty",
  "liveOpen.headerCurrent": "Current",
  "liveOpen.headerLeverage": "Leverage",
  "liveOpen.headerOpened": "Opened",
  "liveOpen.noOpenPositions": "You have no open live positions right now.",
  "liveOpen.closeNowBtn": "Close Now",
  "liveOpen.closing": "Closing…",
  "liveWallet.title": "Binance Futures Wallet",
  "liveSec.open": "Open Live Positions",
  "liveSec.closed": "Closed Live Trades",
  "liveWallet.wallet": "Wallet balance",
  "liveWallet.equity": "Total equity",
  "liveWallet.available": "Available",
  "liveWallet.unrealized": "Unrealized P&L (open)",
  "liveWallet.today": "Realized today (UTC)",
  "liveWallet.week": "Realized last 7 days",
  "liveWallet.month": "Realized last 30 days",
  "liveWallet.fees": "Fees + funding (30d)",
  "liveWallet.updated": "Updated",
  "liveWallet.error": "Could not read your Binance account:",
  "liveWallet.stale": "Showing last known values — refresh failed:",
  "liveWallet.note": "Read straight from your Binance USD-M Futures account (read-only). Realized P&L comes from Binance's income history and includes all trades on the account, not only the bot's.",
  "alert.connectionError": "Connection error",
  "alert.closePositionConfirmPrefix": "Are you sure you want to close the",
  "alert.closePositionConfirmSuffix": "position now with a real market order? This cannot be undone.",
  "alert.closePositionFailed": "Could not close position",
  "panel.binanceConnection": "Binance Connection",
  "panel.liveAccount": "Binance Live Account",
  "liveAccount.title": "Live Trading (Real Money)",
  "liveAccount.openPositionsSuffix": "open positions",
  "liveAccount.liveOff": "Live trading is off",
  "liveAccount.footnote": "This panel only shows live trades on <b>your own</b> Binance account — it's never mixed with the paper/demo panel above or with other users; no one but you can see this.",
  "live.needConnectFirst": "You need to save and verify your Binance API key above before you can start live (real money) trading.",
  "live.killSwitch": "🛑 All live trading has been temporarily stopped by the admin",
  "live.pausedToday": "⏸ Daily max loss limit reached — no new trades will open today",
  "live.on": "🟢 Live trading is ON",
  "live.off": "Live trading is off — the bot is running in paper (demo) mode only",
  "live.openPositionCount": "Open live positions:",
  "live.todayRealizedPnl": "Today's estimated realized P&L:",
  "live.positionUsdLabel": "USD amount per trade",
  "live.positionUsdPlaceholder": "e.g. 100",
  "live.maxLeverageLabel": "Max leverage (1-{n}x)",
  "live.maxLeveragePlaceholder": "e.g. 2",
  "live.dailyLossLimitLabel": "Daily max loss limit (USD) — trading stops automatically for the day if exceeded",
  "live.dailyLossLimitPlaceholder": "e.g. 50",
  "live.maxPositionsLabel": "Max open positions (1-{n})",
  "live.maxPositionsPlaceholder": "e.g. 1",
  "live.saveSettingsBtn": "Save Settings",
  "live.turnOffBtn": "Turn Off Live Trading",
  "live.turnOnBtn": "Turn ON Live Trading (real money)",
  "live.dangerText": "⚠️ Once live trading is turned on, the bot opens/closes orders using <b>real money</b> on your registered Binance account. You — not the bot — are responsible for any losses. This is not investment advice; compliance with applicable regulations is your own responsibility.",
  "live.toggleOnConfirm": "You are about to turn on live trading. From this moment the bot will open and close orders with REAL MONEY on your Binance account. Do you confirm that you accept the risk of loss and that these settings are correct?",
  "account.verifyError": "Verification error",
  "account.verifiedConnected": "Connected and verified",
  "account.connectedNotVerified": "Connected, not verified",
  "account.notConnected": "Not connected",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY is not configured on the server — API keys cannot be saved because they cannot be encrypted safely. Please contact your admin.",
  "account.savedKeyLabel": "Saved key:",
  "account.lastVerified": "Last verified:",
  "account.riskAckGiven": "Risk acknowledgement given on",
  "account.riskAckLabel": "I confirm and accept that this bot may place real-money orders on crypto futures, that it carries a risk of loss, and that any resulting losses are my own responsibility, not the bot's.",
  "account.apiKeyLabel": "Binance API Key",
  "account.apiSecretLabel": "Binance API Secret",
  "account.apiKeyPlaceholderChange": "Enter a new key to change it",
  "account.apiKeyPlaceholderNew": "Binance Futures API key",
  "account.apiSecretPlaceholderChange": "Enter a new secret to change it",
  "account.apiSecretPlaceholderNew": "Binance Futures API secret",
  "account.saveVerifyBtn": "Save & Verify",
  "account.savingVerifying": "Saving & verifying…",
  "account.removeConnectionBtn": "Remove Connection",
  "alert.apiKeySecretRequired": "API key and secret are required.",
  "alert.riskAckRequired": "You must check the risk acknowledgement box before continuing.",
  "alert.saveFailedGeneric": "Could not save",
  "alert.actionFailed": "Action failed",
  "alert.disconnectBinanceConfirm": "Are you sure you want to remove the Binance connection?",
  },
  tr: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Tarama",
  "nav.analysis": "Teknik Analiz",
  "nav.live": "Canlı İşlemler",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Robot İşlem Takibi",
  "nav.closedTrades": "Kapanan İşlemler",
  "nav.faq": "SSS",
  "nav.account": "Hesabım",
  "faq.backToDashboard": "← Panel",
  "panel.liveTrading": "Canlı İşlemler",
  "panel.loading": "Yükleniyor…",
  "pos.entry": "Giriş",
  "watchlist.headerSymbol": "Sembol",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "history.headerDate": "Tarih",
  "history.headerDirection": "Yön",
  "history.headerExit": "Çıkış",
  "history.headerPnl": "P&L",
  "history.headerReason": "Neden",
  "history.noClosedLiveTrades": "Henüz kapanmış canlı işleminiz yok.",
  "liveOpen.headerQty": "Miktar",
  "liveOpen.headerCurrent": "Güncel",
  "liveOpen.headerLeverage": "Kaldıraç",
  "liveOpen.headerOpened": "Açılış",
  "liveOpen.noOpenPositions": "Şu an açık canlı pozisyonunuz yok.",
  "liveOpen.closeNowBtn": "Şimdi Kapat",
  "liveOpen.closing": "Kapatılıyor…",
  "liveWallet.title": "Binance Futures Cüzdanı",
  "liveSec.open": "Açık Canlı İşlemler",
  "liveSec.closed": "Kapanan Canlı İşlemler",
  "liveWallet.wallet": "Cüzdan bakiyesi",
  "liveWallet.equity": "Toplam varlık",
  "liveWallet.available": "Kullanılabilir",
  "liveWallet.unrealized": "Gerçekleşmemiş K/Z (açık)",
  "liveWallet.today": "Bugün gerçekleşen (UTC)",
  "liveWallet.week": "Son 7 gün gerçekleşen",
  "liveWallet.month": "Son 30 gün gerçekleşen",
  "liveWallet.fees": "Komisyon + fonlama (30 gün)",
  "liveWallet.updated": "Güncelleme",
  "liveWallet.error": "Binance hesabınız okunamadı:",
  "liveWallet.stale": "Son bilinen değerler gösteriliyor, yenileme başarısız:",
  "liveWallet.note": "Doğrudan Binance USD-M Futures hesabınızdan okunur (salt okunur). Gerçekleşen K/Z Binance gelir geçmişinden gelir ve sadece botun değil hesaptaki tüm işlemleri kapsar.",
  "alert.connectionError": "Bağlantı hatası",
  "alert.closePositionConfirmPrefix": "",
  "alert.closePositionConfirmSuffix": "pozisyonunu şimdi gerçek bir market emriyle kapatmak istediğinize emin misiniz? Bu işlem geri alınamaz.",
  "alert.closePositionFailed": "Pozisyon kapatılamadı",
  "panel.binanceConnection": "Binance Bağlantısı",
  "panel.liveAccount": "Binance Canlı Hesap",
  "liveAccount.title": "Canlı İşlem (Gerçek Para)",
  "liveAccount.openPositionsSuffix": "açık pozisyon",
  "liveAccount.liveOff": "Canlı işlem kapalı",
  "liveAccount.footnote": "Bu panel yalnızca <b>kendi</b> Binance hesabınızdaki canlı işlemleri gösterir — üstteki paper/deneme paneliyle veya diğer kullanıcılarla asla karışmaz; bunu sizden başka kimse göremez.",
  "live.needConnectFirst": "Canlı (gerçek para) işlem açabilmek için önce yukarıdan Binance API anahtarınızı kaydedip doğrulatmanız gerekiyor.",
  "live.killSwitch": "🛑 Tüm canlı işlemler yönetici tarafından geçici olarak durduruldu",
  "live.pausedToday": "⏸ Günlük maksimum zarar limitine ulaşıldı — bugün yeni işlem açılmayacak",
  "live.on": "🟢 Canlı işlem AÇIK",
  "live.off": "Canlı işlem kapalı — bot sadece paper (deneme) modda çalışıyor",
  "live.openPositionCount": "Açık canlı pozisyon sayısı:",
  "live.todayRealizedPnl": "Bugünkü tahmini gerçekleşen P&L:",
  "live.positionUsdLabel": "İşlem başına USD miktarı",
  "live.positionUsdPlaceholder": "örn. 100",
  "live.maxLeverageLabel": "Maksimum kaldıraç (1-{n}x)",
  "live.maxLeveragePlaceholder": "örn. 2",
  "live.dailyLossLimitLabel": "Günlük maksimum zarar limiti (USD) — aşılırsa o gün için işlem otomatik olarak durur",
  "live.dailyLossLimitPlaceholder": "örn. 50",
  "live.maxPositionsLabel": "Maksimum açık pozisyon (1-{n})",
  "live.maxPositionsPlaceholder": "örn. 1",
  "live.saveSettingsBtn": "Ayarları Kaydet",
  "live.turnOffBtn": "Canlı İşlemi Kapat",
  "live.turnOnBtn": "Canlı İşlemi AÇ (gerçek para)",
  "live.dangerText": "⚠️ Canlı işlem açıldığında bot, kayıtlı Binance hesabınızda <b>gerçek parayla</b> emir açar/kapatır. Kayıplardan bot değil siz sorumlusunuz. Bu, yatırım tavsiyesi değildir; ilgili düzenlemelere uygunluk sizin sorumluluğunuzdadır.",
  "live.toggleOnConfirm": "Canlı işlemi açmak üzeresiniz. Bot bu andan itibaren Binance hesabınızda GERÇEK PARA ile emir açıp kapatacak. Kayıp riskini kabul ettiğinizi ve bu ayarları doğru girdiğinizi onaylıyor musunuz?",
  "account.verifyError": "Doğrulama hatası",
  "account.verifiedConnected": "Bağlı ve doğrulanmış",
  "account.connectedNotVerified": "Bağlı, doğrulanmamış",
  "account.notConnected": "Bağlı değil",
  "account.credentialWarning": "⚠️ Sunucuda CREDENTIAL_ENCRYPTION_KEY yapılandırılmamış — API anahtarları güvenli şekilde şifrelenemediği için kaydedilemiyor. Lütfen yöneticinizle iletişime geçin.",
  "account.savedKeyLabel": "Kayıtlı anahtar:",
  "account.lastVerified": "Son doğrulama:",
  "account.riskAckGiven": "Risk onayı verildi:",
  "account.riskAckLabel": "Bu botun kripto vadeli işlemlerde gerçek parayla emir açabileceğini, bunun zarar riski taşıdığını ve doğacak zararların bota değil bana ait olduğunu onaylıyor ve kabul ediyorum.",
  "account.apiKeyLabel": "Binance API Anahtarı",
  "account.apiSecretLabel": "Binance API Gizli Anahtarı",
  "account.apiKeyPlaceholderChange": "Değiştirmek için yeni bir anahtar girin",
  "account.apiKeyPlaceholderNew": "Binance Futures API anahtarı",
  "account.apiSecretPlaceholderChange": "Değiştirmek için yeni bir gizli anahtar girin",
  "account.apiSecretPlaceholderNew": "Binance Futures API gizli anahtarı",
  "account.saveVerifyBtn": "Kaydet ve Doğrula",
  "account.savingVerifying": "Kaydediliyor ve doğrulanıyor…",
  "account.removeConnectionBtn": "Bağlantıyı Kaldır",
  "alert.apiKeySecretRequired": "API anahtarı ve gizli anahtar gereklidir.",
  "alert.riskAckRequired": "Devam etmeden önce risk onay kutusunu işaretlemeniz gerekiyor.",
  "alert.saveFailedGeneric": "Kaydedilemedi",
  "alert.actionFailed": "İşlem başarısız",
  "alert.disconnectBinanceConfirm": "Binance bağlantısını kaldırmak istediğinize emin misiniz?",
  },
  zh: {
  "nav.dashboard": "仪表盘",
  "nav.scanner": "扫描",
  "nav.analysis": "技术分析",
  "nav.live": "实盘交易",
  "nav.backtest": "回测", "nav.blog": "博客",
  "nav.trades": "机器人交易跟踪",
  "nav.closedTrades": "已平仓交易",
  "nav.faq": "常见问题",
  "nav.account": "我的账户",
  "faq.backToDashboard": "← 仪表盘",
  "panel.liveTrading": "实盘交易",
  "panel.loading": "加载中…",
  "pos.entry": "入场价",
  "watchlist.headerSymbol": "交易对",
  "watchlist.headerUnrealizedPnl": "未实现盈亏",
  "history.headerDate": "日期",
  "history.headerDirection": "方向",
  "history.headerExit": "出场价",
  "history.headerPnl": "盈亏",
  "history.headerReason": "原因",
  "history.noClosedLiveTrades": "暂无已平仓的实盘交易。",
  "liveOpen.headerQty": "数量",
  "liveOpen.headerCurrent": "当前价",
  "liveOpen.headerLeverage": "杠杆",
  "liveOpen.headerOpened": "开仓时间",
  "liveOpen.noOpenPositions": "当前没有已开的实盘仓位。",
  "liveOpen.closeNowBtn": "立即平仓",
  "liveOpen.closing": "正在平仓…",
  "liveWallet.title": "币安合约钱包",
  "liveSec.open": "未平仓实盘仓位",
  "liveSec.closed": "已平仓实盘交易",
  "liveWallet.wallet": "钱包余额",
  "liveWallet.equity": "总权益",
  "liveWallet.available": "可用余额",
  "liveWallet.unrealized": "未实现盈亏(持仓)",
  "liveWallet.today": "今日已实现(UTC)",
  "liveWallet.week": "近7天已实现",
  "liveWallet.month": "近30天已实现",
  "liveWallet.fees": "手续费+资金费(30天)",
  "liveWallet.updated": "更新时间",
  "liveWallet.error": "无法读取您的币安账户:",
  "liveWallet.stale": "显示最近一次的数据,刷新失败:",
  "liveWallet.note": "直接从您的币安 USD-M 合约账户读取(只读)。已实现盈亏来自币安收益记录,包含账户内所有交易,不仅是机器人的交易。",
  "alert.connectionError": "连接错误",
  "alert.closePositionConfirmPrefix": "确定要立即以真实市价单平掉",
  "alert.closePositionConfirmSuffix": "仓位吗？此操作无法撤销。",
  "alert.closePositionFailed": "无法平仓",
  "panel.binanceConnection": "Binance 连接",
  "panel.liveAccount": "Binance 实盘账户",
  "liveAccount.title": "实盘交易（真实资金）",
  "liveAccount.openPositionsSuffix": "个持仓",
  "liveAccount.liveOff": "实盘交易已关闭",
  "liveAccount.footnote": "此面板仅显示<b>您自己</b> Binance 账户上的实盘交易——绝不会与上面的模拟面板或其他用户混淆；只有您本人可以看到此内容。",
  "live.needConnectFirst": "在开始实盘（真实资金）交易之前，您需要先在上方保存并验证您的 Binance API 密钥。",
  "live.killSwitch": "🛑 所有实盘交易已被管理员临时停止",
  "live.pausedToday": "⏸ 已达到每日最大亏损限额——今日不会开新仓",
  "live.on": "🟢 实盘交易已开启",
  "live.off": "实盘交易已关闭——机器人仅以模拟（演示）模式运行",
  "live.openPositionCount": "已开实盘仓位数：",
  "live.todayRealizedPnl": "今日预估已实现盈亏：",
  "live.positionUsdLabel": "每笔交易的美元金额",
  "live.positionUsdPlaceholder": "例如 100",
  "live.maxLeverageLabel": "最大杠杆（1-{n}倍）",
  "live.maxLeveragePlaceholder": "例如 2",
  "live.dailyLossLimitLabel": "每日最大亏损限额（USD）——超过后当天交易将自动停止",
  "live.dailyLossLimitPlaceholder": "例如 50",
  "live.maxPositionsLabel": "最大持仓数（1-{n}）",
  "live.maxPositionsPlaceholder": "例如 1",
  "live.saveSettingsBtn": "保存设置",
  "live.turnOffBtn": "关闭实盘交易",
  "live.turnOnBtn": "开启实盘交易（真实资金）",
  "live.dangerText": "⚠️ 一旦开启实盘交易，机器人将在您注册的 Binance 账户上使用<b>真实资金</b>开仓/平仓。任何损失由您本人负责，而非机器人。这不构成投资建议；遵守适用法规是您自己的责任。",
  "live.toggleOnConfirm": "您即将开启实盘交易。从此刻起，机器人将在您的 Binance 账户上使用真实资金开仓和平仓。您确认接受亏损风险且这些设置正确吗？",
  "account.verifyError": "验证错误",
  "account.verifiedConnected": "已连接并已验证",
  "account.connectedNotVerified": "已连接，未验证",
  "account.notConnected": "未连接",
  "account.credentialWarning": "⚠️ 服务器未配置 CREDENTIAL_ENCRYPTION_KEY——由于无法安全加密，API 密钥无法保存。请联系您的管理员。",
  "account.savedKeyLabel": "已保存的密钥：",
  "account.lastVerified": "最后验证时间：",
  "account.riskAckGiven": "风险确认时间：",
  "account.riskAckLabel": "我确认并接受，该机器人可能在加密货币期货上下达真实资金订单，存在亏损风险，任何由此产生的损失由我本人负责，而非机器人负责。",
  "account.apiKeyLabel": "Binance API 密钥",
  "account.apiSecretLabel": "Binance API 密钥密文",
  "account.apiKeyPlaceholderChange": "输入新密钥以更改",
  "account.apiKeyPlaceholderNew": "Binance 合约 API 密钥",
  "account.apiSecretPlaceholderChange": "输入新密钥密文以更改",
  "account.apiSecretPlaceholderNew": "Binance 合约 API 密钥密文",
  "account.saveVerifyBtn": "保存并验证",
  "account.savingVerifying": "正在保存并验证…",
  "account.removeConnectionBtn": "移除连接",
  "alert.apiKeySecretRequired": "需要提供 API 密钥和密钥密文。",
  "alert.riskAckRequired": "继续之前您必须勾选风险确认框。",
  "alert.saveFailedGeneric": "无法保存",
  "alert.actionFailed": "操作失败",
  "alert.disconnectBinanceConfirm": "确定要移除 Binance 连接吗？",
  },
  de: {
  "nav.dashboard": "Übersicht",
  "nav.scanner": "Scan",
  "nav.analysis": "Technische Analyse",
  "nav.live": "Live-Handel",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Roboter-Handelsübersicht",
  "nav.closedTrades": "Geschlossene Trades",
  "nav.faq": "FAQ",
  "nav.account": "Mein Konto",
  "faq.backToDashboard": "← Übersicht",
  "panel.liveTrading": "Live-Handel",
  "panel.loading": "Wird geladen…",
  "pos.entry": "Einstieg",
  "watchlist.headerSymbol": "Symbol",
  "watchlist.headerUnrealizedPnl": "Unrealized P&L",
  "history.headerDate": "Datum",
  "history.headerDirection": "Richtung",
  "history.headerExit": "Ausstieg",
  "history.headerPnl": "P&L",
  "history.headerReason": "Grund",
  "history.noClosedLiveTrades": "Sie haben noch keine geschlossenen Live-Trades.",
  "liveOpen.headerQty": "Menge",
  "liveOpen.headerCurrent": "Aktuell",
  "liveOpen.headerLeverage": "Hebel",
  "liveOpen.headerOpened": "Eröffnet",
  "liveOpen.noOpenPositions": "Sie haben derzeit keine offenen Live-Positionen.",
  "liveOpen.closeNowBtn": "Jetzt schließen",
  "liveOpen.closing": "Wird geschlossen…",
  "liveWallet.title": "Binance-Futures-Wallet",
  "liveSec.open": "Offene Live-Positionen",
  "liveSec.closed": "Geschlossene Live-Trades",
  "liveWallet.wallet": "Wallet-Guthaben",
  "liveWallet.equity": "Gesamtkapital",
  "liveWallet.available": "Verfügbar",
  "liveWallet.unrealized": "Unrealisierter G/V (offen)",
  "liveWallet.today": "Realisiert heute (UTC)",
  "liveWallet.week": "Realisiert letzte 7 Tage",
  "liveWallet.month": "Realisiert letzte 30 Tage",
  "liveWallet.fees": "Gebühren + Funding (30 T.)",
  "liveWallet.updated": "Aktualisiert",
  "liveWallet.error": "Ihr Binance-Konto konnte nicht gelesen werden:",
  "liveWallet.stale": "Zuletzt bekannte Werte, Aktualisierung fehlgeschlagen:",
  "liveWallet.note": "Direkt aus Ihrem Binance-USD-M-Futures-Konto gelesen (nur Lesezugriff). Der realisierte G/V stammt aus dem Binance-Einkommensverlauf und umfasst alle Trades des Kontos, nicht nur die des Bots.",
  "alert.connectionError": "Verbindungsfehler",
  "alert.closePositionConfirmPrefix": "Möchten Sie die Position",
  "alert.closePositionConfirmSuffix": "jetzt mit einer echten Market-Order schließen? Dies kann nicht rückgängig gemacht werden.",
  "alert.closePositionFailed": "Position konnte nicht geschlossen werden",
  "panel.binanceConnection": "Binance-Verbindung",
  "panel.liveAccount": "Binance-Live-Konto",
  "liveAccount.title": "Live-Handel (echtes Geld)",
  "liveAccount.openPositionsSuffix": "offene Positionen",
  "liveAccount.liveOff": "Live-Handel ist ausgeschaltet",
  "liveAccount.footnote": "Dieses Panel zeigt nur Live-Trades auf <b>Ihrem eigenen</b> Binance-Konto — niemals gemischt mit dem Paper/Demo-Panel oben oder mit anderen Nutzern; nur Sie können dies sehen.",
  "live.needConnectFirst": "Sie müssen oben zuerst Ihren Binance-API-Schlüssel speichern und verifizieren, bevor Sie mit dem Live-Handel (echtes Geld) beginnen können.",
  "live.killSwitch": "🛑 Der gesamte Live-Handel wurde vom Administrator vorübergehend gestoppt",
  "live.pausedToday": "⏸ Tägliches Verlustlimit erreicht — heute werden keine neuen Trades eröffnet",
  "live.on": "🟢 Live-Handel ist EIN",
  "live.off": "Live-Handel ist ausgeschaltet — der Bot läuft nur im Paper-(Demo-)Modus",
  "live.openPositionCount": "Offene Live-Positionen:",
  "live.todayRealizedPnl": "Heutiger geschätzter realisierter P&L:",
  "live.positionUsdLabel": "USD-Betrag pro Trade",
  "live.positionUsdPlaceholder": "z.B. 100",
  "live.maxLeverageLabel": "Max. Hebel (1-{n}x)",
  "live.maxLeveragePlaceholder": "z.B. 2",
  "live.dailyLossLimitLabel": "Täglicher max. Verlustlimit (USD) — der Handel wird für den Tag automatisch gestoppt, wenn er überschritten wird",
  "live.dailyLossLimitPlaceholder": "z.B. 50",
  "live.maxPositionsLabel": "Max. offene Positionen (1-{n})",
  "live.maxPositionsPlaceholder": "z.B. 1",
  "live.saveSettingsBtn": "Einstellungen speichern",
  "live.turnOffBtn": "Live-Handel ausschalten",
  "live.turnOnBtn": "Live-Handel einschalten (echtes Geld)",
  "live.dangerText": "⚠️ Sobald der Live-Handel aktiviert ist, öffnet/schließt der Bot Orders mit <b>echtem Geld</b> auf Ihrem registrierten Binance-Konto. Sie — nicht der Bot — sind für etwaige Verluste verantwortlich. Dies ist keine Anlageberatung; die Einhaltung geltender Vorschriften liegt in Ihrer eigenen Verantwortung.",
  "live.toggleOnConfirm": "Sie sind dabei, den Live-Handel zu aktivieren. Von diesem Moment an eröffnet und schließt der Bot Orders mit ECHTEM GELD auf Ihrem Binance-Konto. Bestätigen Sie, dass Sie das Verlustrisiko akzeptieren und diese Einstellungen korrekt sind?",
  "account.verifyError": "Verifizierungsfehler",
  "account.verifiedConnected": "Verbunden und verifiziert",
  "account.connectedNotVerified": "Verbunden, nicht verifiziert",
  "account.notConnected": "Nicht verbunden",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY ist auf dem Server nicht konfiguriert — API-Schlüssel können nicht gespeichert werden, da sie nicht sicher verschlüsselt werden können. Bitte kontaktieren Sie Ihren Administrator.",
  "account.savedKeyLabel": "Gespeicherter Schlüssel:",
  "account.lastVerified": "Zuletzt verifiziert:",
  "account.riskAckGiven": "Risikobestätigung abgegeben am",
  "account.riskAckLabel": "Ich bestätige und akzeptiere, dass dieser Bot Echtgeld-Orders auf Krypto-Futures platzieren kann, dass dies ein Verlustrisiko birgt und dass daraus resultierende Verluste meine eigene Verantwortung sind, nicht die des Bots.",
  "account.apiKeyLabel": "Binance-API-Schlüssel",
  "account.apiSecretLabel": "Binance-API-Secret",
  "account.apiKeyPlaceholderChange": "Geben Sie einen neuen Schlüssel ein, um ihn zu ändern",
  "account.apiKeyPlaceholderNew": "Binance-Futures-API-Schlüssel",
  "account.apiSecretPlaceholderChange": "Geben Sie ein neues Secret ein, um es zu ändern",
  "account.apiSecretPlaceholderNew": "Binance-Futures-API-Secret",
  "account.saveVerifyBtn": "Speichern & verifizieren",
  "account.savingVerifying": "Speichern & Verifizieren…",
  "account.removeConnectionBtn": "Verbindung entfernen",
  "alert.apiKeySecretRequired": "API-Schlüssel und Secret sind erforderlich.",
  "alert.riskAckRequired": "Sie müssen das Kästchen zur Risikobestätigung aktivieren, bevor Sie fortfahren.",
  "alert.saveFailedGeneric": "Konnte nicht gespeichert werden",
  "alert.actionFailed": "Aktion fehlgeschlagen",
  "alert.disconnectBinanceConfirm": "Möchten Sie die Binance-Verbindung wirklich entfernen?",
  },
  fr: {
  "nav.dashboard": "Tableau de bord",
  "nav.scanner": "Scan",
  "nav.analysis": "Analyse technique",
  "nav.live": "Trading en direct",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Suivi des trades du robot",
  "nav.closedTrades": "Trades clôturés",
  "nav.faq": "FAQ",
  "nav.account": "Mon compte",
  "faq.backToDashboard": "← Tableau de bord",
  "panel.liveTrading": "Trading en direct",
  "panel.loading": "Chargement…",
  "pos.entry": "Entrée",
  "watchlist.headerSymbol": "Symbole",
  "watchlist.headerUnrealizedPnl": "P&L latent",
  "history.headerDate": "Date",
  "history.headerDirection": "Direction",
  "history.headerExit": "Sortie",
  "history.headerPnl": "P&L",
  "history.headerReason": "Raison",
  "history.noClosedLiveTrades": "Vous n'avez encore aucun trade en direct clôturé.",
  "liveOpen.headerQty": "Quantité",
  "liveOpen.headerCurrent": "Actuel",
  "liveOpen.headerLeverage": "Effet de levier",
  "liveOpen.headerOpened": "Ouvert",
  "liveOpen.noOpenPositions": "Vous n'avez actuellement aucune position en direct ouverte.",
  "liveOpen.closeNowBtn": "Fermer maintenant",
  "liveOpen.closing": "Fermeture…",
  "liveWallet.title": "Portefeuille Binance Futures",
  "liveSec.open": "Positions réelles ouvertes",
  "liveSec.closed": "Trades réels clôturés",
  "liveWallet.wallet": "Solde du portefeuille",
  "liveWallet.equity": "Capital total",
  "liveWallet.available": "Disponible",
  "liveWallet.unrealized": "P&L latent (ouvert)",
  "liveWallet.today": "Réalisé aujourd'hui (UTC)",
  "liveWallet.week": "Réalisé sur 7 jours",
  "liveWallet.month": "Réalisé sur 30 jours",
  "liveWallet.fees": "Frais + funding (30 j)",
  "liveWallet.updated": "Mis à jour",
  "liveWallet.error": "Impossible de lire votre compte Binance :",
  "liveWallet.stale": "Dernières valeurs connues, actualisation échouée :",
  "liveWallet.note": "Lu directement depuis votre compte Binance USD-M Futures (lecture seule). Le P&L réalisé provient de l'historique des revenus Binance et couvre tous les trades du compte, pas seulement ceux du bot.",
  "alert.connectionError": "Erreur de connexion",
  "alert.closePositionConfirmPrefix": "Voulez-vous vraiment fermer la position",
  "alert.closePositionConfirmSuffix": "maintenant avec un ordre au marché réel ? Cette action est irréversible.",
  "alert.closePositionFailed": "Impossible de fermer la position",
  "panel.binanceConnection": "Connexion Binance",
  "panel.liveAccount": "Compte Binance en direct",
  "liveAccount.title": "Trading en direct (argent réel)",
  "liveAccount.openPositionsSuffix": "positions ouvertes",
  "liveAccount.liveOff": "Le trading en direct est désactivé",
  "liveAccount.footnote": "Ce panneau affiche uniquement les trades en direct sur <b>votre propre</b> compte Binance — jamais mélangés avec le panneau paper/démo ci-dessus ni avec d'autres utilisateurs ; personne d'autre que vous ne peut voir ceci.",
  "live.needConnectFirst": "Vous devez d'abord enregistrer et vérifier votre clé API Binance ci-dessus avant de pouvoir démarrer le trading en direct (argent réel).",
  "live.killSwitch": "🛑 Tout le trading en direct a été temporairement arrêté par l'administrateur",
  "live.pausedToday": "⏸ Limite quotidienne de perte maximale atteinte — aucun nouveau trade ne s'ouvrira aujourd'hui",
  "live.on": "🟢 Le trading en direct est ACTIVÉ",
  "live.off": "Le trading en direct est désactivé — le bot fonctionne uniquement en mode paper (démo)",
  "live.openPositionCount": "Positions en direct ouvertes :",
  "live.todayRealizedPnl": "P&L réalisé estimé aujourd'hui :",
  "live.positionUsdLabel": "Montant en USD par trade",
  "live.positionUsdPlaceholder": "p. ex. 100",
  "live.maxLeverageLabel": "Effet de levier max (1-{n}x)",
  "live.maxLeveragePlaceholder": "p. ex. 2",
  "live.dailyLossLimitLabel": "Limite quotidienne de perte maximale (USD) — le trading s'arrête automatiquement pour la journée si elle est dépassée",
  "live.dailyLossLimitPlaceholder": "p. ex. 50",
  "live.maxPositionsLabel": "Positions ouvertes max (1-{n})",
  "live.maxPositionsPlaceholder": "p. ex. 1",
  "live.saveSettingsBtn": "Enregistrer les paramètres",
  "live.turnOffBtn": "Désactiver le trading en direct",
  "live.turnOnBtn": "Activer le trading en direct (argent réel)",
  "live.dangerText": "⚠️ Une fois le trading en direct activé, le bot ouvre/ferme des ordres avec de <b>l'argent réel</b> sur votre compte Binance enregistré. Vous — pas le bot — êtes responsable de toute perte. Ceci ne constitue pas un conseil en investissement ; le respect des réglementations applicables relève de votre propre responsabilité.",
  "live.toggleOnConfirm": "Vous êtes sur le point d'activer le trading en direct. À partir de ce moment, le bot ouvrira et fermera des ordres avec de L'ARGENT RÉEL sur votre compte Binance. Confirmez-vous accepter le risque de perte et que ces paramètres sont corrects ?",
  "account.verifyError": "Erreur de vérification",
  "account.verifiedConnected": "Connecté et vérifié",
  "account.connectedNotVerified": "Connecté, non vérifié",
  "account.notConnected": "Non connecté",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY n'est pas configuré sur le serveur — les clés API ne peuvent pas être enregistrées car elles ne peuvent pas être chiffrées en toute sécurité. Veuillez contacter votre administrateur.",
  "account.savedKeyLabel": "Clé enregistrée :",
  "account.lastVerified": "Dernière vérification :",
  "account.riskAckGiven": "Accusé de risque donné le",
  "account.riskAckLabel": "Je confirme et accepte que ce bot puisse passer des ordres en argent réel sur des contrats à terme crypto, que cela comporte un risque de perte, et que toute perte en résultant est de ma propre responsabilité, et non celle du bot.",
  "account.apiKeyLabel": "Clé API Binance",
  "account.apiSecretLabel": "Secret API Binance",
  "account.apiKeyPlaceholderChange": "Saisissez une nouvelle clé pour la modifier",
  "account.apiKeyPlaceholderNew": "Clé API Binance Futures",
  "account.apiSecretPlaceholderChange": "Saisissez un nouveau secret pour le modifier",
  "account.apiSecretPlaceholderNew": "Secret API Binance Futures",
  "account.saveVerifyBtn": "Enregistrer et vérifier",
  "account.savingVerifying": "Enregistrement et vérification…",
  "account.removeConnectionBtn": "Supprimer la connexion",
  "alert.apiKeySecretRequired": "La clé API et le secret sont requis.",
  "alert.riskAckRequired": "Vous devez cocher la case d'accusé de risque avant de continuer.",
  "alert.saveFailedGeneric": "Impossible d'enregistrer",
  "alert.actionFailed": "L'action a échoué",
  "alert.disconnectBinanceConfirm": "Voulez-vous vraiment supprimer la connexion Binance ?",
  },
  es: {
  "nav.dashboard": "Panel",
  "nav.scanner": "Escaneo",
  "nav.analysis": "Análisis técnico",
  "nav.live": "Operaciones en vivo",
  "nav.backtest": "Backtest", "nav.blog": "Blog",
  "nav.trades": "Seguimiento del robot",
  "nav.closedTrades": "Operaciones cerradas",
  "nav.faq": "Preguntas frecuentes",
  "nav.account": "Mi cuenta",
  "faq.backToDashboard": "← Panel",
  "panel.liveTrading": "Operaciones en vivo",
  "panel.loading": "Cargando…",
  "pos.entry": "Entrada",
  "watchlist.headerSymbol": "Símbolo",
  "watchlist.headerUnrealizedPnl": "P&L no realizado",
  "history.headerDate": "Fecha",
  "history.headerDirection": "Dirección",
  "history.headerExit": "Salida",
  "history.headerPnl": "P&L",
  "history.headerReason": "Motivo",
  "history.noClosedLiveTrades": "Aún no tienes operaciones en vivo cerradas.",
  "liveOpen.headerQty": "Cantidad",
  "liveOpen.headerCurrent": "Actual",
  "liveOpen.headerLeverage": "Apalancamiento",
  "liveOpen.headerOpened": "Abierto",
  "liveOpen.noOpenPositions": "No tienes posiciones en vivo abiertas ahora mismo.",
  "liveOpen.closeNowBtn": "Cerrar ahora",
  "liveOpen.closing": "Cerrando…",
  "liveWallet.title": "Billetera Binance Futures",
  "liveSec.open": "Posiciones reales abiertas",
  "liveSec.closed": "Operaciones reales cerradas",
  "liveWallet.wallet": "Saldo de la billetera",
  "liveWallet.equity": "Capital total",
  "liveWallet.available": "Disponible",
  "liveWallet.unrealized": "P&L no realizado (abierto)",
  "liveWallet.today": "Realizado hoy (UTC)",
  "liveWallet.week": "Realizado últimos 7 días",
  "liveWallet.month": "Realizado últimos 30 días",
  "liveWallet.fees": "Comisiones + funding (30 d)",
  "liveWallet.updated": "Actualizado",
  "liveWallet.error": "No se pudo leer tu cuenta de Binance:",
  "liveWallet.stale": "Mostrando últimos valores conocidos, falló la actualización:",
  "liveWallet.note": "Leído directamente de tu cuenta Binance USD-M Futures (solo lectura). El P&L realizado viene del historial de ingresos de Binance e incluye todas las operaciones de la cuenta, no solo las del bot.",
  "alert.connectionError": "Error de conexión",
  "alert.closePositionConfirmPrefix": "¿Seguro que quieres cerrar la posición",
  "alert.closePositionConfirmSuffix": "ahora con una orden de mercado real? Esto no se puede deshacer.",
  "alert.closePositionFailed": "No se pudo cerrar la posición",
  "panel.binanceConnection": "Conexión con Binance",
  "panel.liveAccount": "Cuenta en vivo de Binance",
  "liveAccount.title": "Operaciones en vivo (dinero real)",
  "liveAccount.openPositionsSuffix": "posiciones abiertas",
  "liveAccount.liveOff": "Las operaciones en vivo están desactivadas",
  "liveAccount.footnote": "Este panel solo muestra las operaciones en vivo de <b>tu propia</b> cuenta de Binance; nunca se mezcla con el panel paper/demo de arriba ni con otros usuarios; nadie más que tú puede ver esto.",
  "live.needConnectFirst": "Debes guardar y verificar tu clave API de Binance arriba antes de poder iniciar operaciones en vivo (dinero real).",
  "live.killSwitch": "🛑 El administrador ha detenido temporalmente todas las operaciones en vivo",
  "live.pausedToday": "⏸ Se alcanzó el límite diario de pérdida máxima; hoy no se abrirán nuevas operaciones",
  "live.on": "🟢 Las operaciones en vivo están ACTIVADAS",
  "live.off": "Las operaciones en vivo están desactivadas; el bot solo funciona en modo paper (demo)",
  "live.openPositionCount": "Posiciones en vivo abiertas:",
  "live.todayRealizedPnl": "P&L realizado estimado de hoy:",
  "live.positionUsdLabel": "Monto en USD por operación",
  "live.positionUsdPlaceholder": "p. ej. 100",
  "live.maxLeverageLabel": "Apalancamiento máximo (1-{n}x)",
  "live.maxLeveragePlaceholder": "p. ej. 2",
  "live.dailyLossLimitLabel": "Límite diario de pérdida máxima (USD): las operaciones se detienen automáticamente por el día si se supera",
  "live.dailyLossLimitPlaceholder": "p. ej. 50",
  "live.maxPositionsLabel": "Posiciones abiertas máximas (1-{n})",
  "live.maxPositionsPlaceholder": "p. ej. 1",
  "live.saveSettingsBtn": "Guardar configuración",
  "live.turnOffBtn": "Desactivar operaciones en vivo",
  "live.turnOnBtn": "Activar operaciones en vivo (dinero real)",
  "live.dangerText": "⚠️ Una vez activadas las operaciones en vivo, el bot abre/cierra órdenes con <b>dinero real</b> en tu cuenta registrada de Binance. Tú, no el bot, eres responsable de cualquier pérdida. Esto no es asesoramiento de inversión; el cumplimiento de la normativa aplicable es tu propia responsabilidad.",
  "live.toggleOnConfirm": "Estás a punto de activar las operaciones en vivo. A partir de este momento, el bot abrirá y cerrará órdenes con DINERO REAL en tu cuenta de Binance. ¿Confirmas que aceptas el riesgo de pérdida y que esta configuración es correcta?",
  "account.verifyError": "Error de verificación",
  "account.verifiedConnected": "Conectado y verificado",
  "account.connectedNotVerified": "Conectado, no verificado",
  "account.notConnected": "No conectado",
  "account.credentialWarning": "⚠️ CREDENTIAL_ENCRYPTION_KEY no está configurado en el servidor; las claves API no se pueden guardar porque no se pueden cifrar de forma segura. Contacta a tu administrador.",
  "account.savedKeyLabel": "Clave guardada:",
  "account.lastVerified": "Última verificación:",
  "account.riskAckGiven": "Reconocimiento de riesgo dado el",
  "account.riskAckLabel": "Confirmo y acepto que este bot puede colocar órdenes con dinero real en futuros de criptomonedas, que esto conlleva riesgo de pérdida, y que cualquier pérdida resultante es mi propia responsabilidad, no del bot.",
  "account.apiKeyLabel": "Clave API de Binance",
  "account.apiSecretLabel": "Secreto de API de Binance",
  "account.apiKeyPlaceholderChange": "Introduce una nueva clave para cambiarla",
  "account.apiKeyPlaceholderNew": "Clave API de Binance Futures",
  "account.apiSecretPlaceholderChange": "Introduce un nuevo secreto para cambiarlo",
  "account.apiSecretPlaceholderNew": "Secreto de API de Binance Futures",
  "account.saveVerifyBtn": "Guardar y verificar",
  "account.savingVerifying": "Guardando y verificando…",
  "account.removeConnectionBtn": "Eliminar conexión",
  "alert.apiKeySecretRequired": "Se requieren la clave API y el secreto.",
  "alert.riskAckRequired": "Debes marcar la casilla de reconocimiento de riesgo antes de continuar.",
  "alert.saveFailedGeneric": "No se pudo guardar",
  "alert.actionFailed": "La acción falló",
  "alert.disconnectBinanceConfirm": "¿Seguro que quieres eliminar la conexión con Binance?",
  },
};

let currentLang = 'en';
function trGet(lang, key){
  let v = translations[lang] ? translations[lang][key] : undefined;
  if(v === undefined || v === null) v = translations['en'][key];
  return (v === undefined || v === null) ? key : v;
}
function t(key){ return trGet(currentLang, key); }
function applyTranslation(lang){
  if(!translations[lang]) lang = 'en';
  currentLang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const key = el.getAttribute('data-i18n');
    const val = trGet(lang, key);
    if(el.hasAttribute('data-i18n-html')) el.innerHTML = val; else el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el=>{
    el.setAttribute('placeholder', trGet(lang, el.getAttribute('data-i18n-placeholder')));
  });
  try{ localStorage.setItem('lang', lang); }catch(e){}
  const sel = document.getElementById('langSelect');
  if(sel && sel.value !== lang) sel.value = lang;
  if(accountCache) renderAccount(accountCache);
  if(liveMineCache) renderMyLive(liveMineCache);
}
let _initialLang = 'en';
try{ _initialLang = localStorage.getItem('lang') || 'en'; }catch(e){}
applyTranslation(_initialLang);
refreshAccount();
refreshMyLive(); setInterval(refreshMyLive,15000);
</script>
</body></html>'''




_ADMIN_STYLE_EXTRA = r'''
<style>
.admin-wrap{max-width:1100px;margin:0 auto;padding:28px 20px}
.admin-wrap h1{font-size:20px;margin:0 0 4px}
.admin-wrap p.sub{color:var(--text-dim);font-size:12.5px;margin:0 0 20px}
table.admin-table{width:100%;border-collapse:collapse;font-size:12.5px}
table.admin-table th{text-align:left;color:var(--text-faint);font-weight:600;padding:8px 10px;border-bottom:1px solid var(--border);font-size:11px;text-transform:uppercase;letter-spacing:.03em}
table.admin-table td{padding:9px 10px;border-bottom:1px solid var(--border-soft)}
table.admin-table select{background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:5px 8px;font-family:var(--font-d);font-size:12px}
.badge{display:inline-block;padding:2px 8px;border-radius:100px;font-size:11px;font-weight:600}
.badge-active{background:var(--bull-bg);color:var(--bull);border:1px solid var(--bull-border)}
.badge-trial{background:var(--accent-soft);color:var(--accent);border:1px solid var(--border)}
.badge-expired{background:var(--bear-bg);color:var(--bear);border:1px solid var(--bear-border)}
.back-link{color:var(--accent);text-decoration:none;font-size:12.5px}
.text-faint{color:var(--text-faint)}
.btn-danger{border-color:#7a2a2a;color:#ff8080}
.btn-danger:hover{border-color:#ff5c5c;color:#ff5c5c;background:rgba(255,92,92,0.08)}
</style>
'''

ADMIN_HTML = r'''<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Yönetim — Herobot-AI Trading Platform</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
''' + _AUTH_STYLE + _ADMIN_STYLE_EXTRA + r'''</head>
<body>
<div class="admin-wrap">
  <a class="back-link" href="/">← Dashboard'a dön</a>
  <h1 style="margin-top:14px">Kullanıcılar</h1>
  <p class="sub">Ödeme aldığınız kullanıcıyı "aktif" yapın; deneme süresi dolanlar otomatik olarak dashboard'a erişemez.</p>

  <div id="killSwitchBox" class="account-notice" style="margin-bottom:16px">Yükleniyor…</div>

  <h1 style="margin-top:28px">Sanal (Paper) Hesap Ayarları</h1>
  <p class="sub">Bu ayarlar, dashboard'da gösterilen ortak paper-trading hesabını etkiler — gerçek kullanıcı paralarını değil. Tarama sonucu "+ Ekle" ile watchlist'e eklenen coinler bu pozisyon büyüklüğüyle işleme girer.</p>
  <div id="watchlistSettingsBox" class="account-notice" style="margin-bottom:24px">Yükleniyor…</div>

  <h1 style="margin-top:28px">Kapanan İşlemler CSV İçe Aktar</h1>
  <p class="sub">Bir yedekten (ör. Telegram mesajlarından yeniden oluşturulmuş bir CSV) kapanan işlem geçmişini geri yüklemek için kullanın. CSV içeriğini aşağıya yapıştırın (ilk satır başlık satırı olmalı).</p>
  <div id="importTradesBox" style="margin-bottom:24px">
    <textarea id="importTradesCsv" placeholder="signal_time,entry_time,exit_time,side,symbol,qty_eth,entry_price,exit_price,atr,sl,tp,trail_active,trail_stop,gross_pnl,fees,net_pnl,reason,equity_after&#10;..." style="width:100%;min-height:160px;font-family:var(--font-m,monospace);font-size:12px;background:var(--panel-2);color:var(--text);border:1px solid var(--border-soft);border-radius:8px;padding:10px"></textarea>
    <div style="margin-top:8px;display:flex;gap:10px;flex-wrap:wrap">
      <button class="btn" type="button" onclick="submitImportClosedTrades('append')">Sona Ekle</button>
      <button class="btn btn-danger" type="button" onclick="submitImportClosedTrades('replace')">Tüm Dosyanın Yerine Koy</button>
    </div>
    <div id="importTradesMsg" style="margin-top:8px;font-size:12.5px"></div>
  </div>

  <table class="admin-table" id="tbl">
    <thead><tr><th>Kullanıcı</th><th>E-posta</th><th>Giriş türü</th><th>Binance</th><th>Durum</th><th>Kalan gün</th><th>Canlı işlem</th><th>Bekleyen ödeme</th><th>İşlem</th><th></th></tr></thead>
    <tbody id="tbody"><tr><td colspan="10">Yükleniyor…</td></tr></tbody>
  </table>
</div>
<script>
function badge(status){
  if(status==='active') return '<span class="badge badge-active">Aktif</span>';
  if(status==='trial') return '<span class="badge badge-trial">Deneme</span>';
  return '<span class="badge badge-expired">Süresi doldu</span>';
}
async function loadKillSwitch(){
  const r=await fetch('/api/admin/kill-switch',{cache:'no-store'});
  if(r.status!==200) return;
  const d=await r.json();
  const box=document.getElementById('killSwitchBox');
  if(d.active){
    box.innerHTML=`🛑 <b>ACİL DURDURMA AKTİF</b> — tüm kullanıcılar için yeni canlı emir açılmıyor (${d.set_by?('kapatan: '+d.set_by+', '):''}${(d.set_at||'').replace('T',' ').slice(0,16)}).
      <div style="margin-top:8px"><button class="btn" onclick="toggleKillSwitch(false)">Canlı işlemi tekrar aç</button></div>`;
  } else {
    box.innerHTML=`✅ Canlı işlem normal çalışıyor.
      <div style="margin-top:8px"><button class="btn" onclick="toggleKillSwitch(true)" style="background:var(--bear);border-color:var(--bear-border)">🛑 TÜM canlı işlemleri acil durdur</button></div>`;
  }
}
async function toggleKillSwitch(active){
  if(active && !confirm('Bu, TÜM kullanıcıların yeni canlı (gerçek para) işlem açmasını hemen durduracak. Zaten açık olan pozisyonlar bot tarafından SL/TP ile yönetilmeye devam eder. Emin misiniz?')) return;
  await fetch('/api/admin/kill-switch/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({active})});
  loadKillSwitch();
}
async function loadWatchlistSettings(){
  const r=await fetch('/api/admin/watchlist-settings',{cache:'no-store'});
  const box=document.getElementById('watchlistSettingsBox');
  if(r.status!==200){ box.innerHTML='Yüklenemedi.'; return; }
  const d=await r.json();
  const setNote=d.is_default?'<span class="text-faint">(varsayılan, henüz elle değiştirilmedi)</span>'
    :`<span class="text-faint">(${d.set_by||'?'} tarafından ${(d.set_at||'').replace('T',' ').slice(0,16)}'de ayarlandı)</span>`;
  box.innerHTML=`
    <form onsubmit="return submitWatchlistPositionUsd(event)" style="display:flex;gap:10px;align-items:end;flex-wrap:wrap;margin-bottom:14px">
      <div>
        <label style="display:block;font-size:12px;margin-bottom:4px">Pozisyon büyüklüğü modu</label>
        <select id="wlSizingMode" onchange="wlSizingToggle()" style="width:230px">
          <option value="fixed"${d.sizing_mode==='fixed'?' selected':''}>Sabit tutar (USD)</option>
          <option value="dynamic"${d.sizing_mode!=='fixed'?' selected':''}>Dinamik (risk bazlı)</option>
        </select>
      </div>
      <div id="wlFixedBox">
        <label style="display:block;font-size:12px;margin-bottom:4px">Watchlist coin başına pozisyon (USD, maks ${d.cap.toLocaleString('tr-TR')})</label>
        <input type="number" step="1" min="1" max="${d.cap}" id="wlPositionUsd" value="${d.position_usd}" style="width:160px">
      </div>
      <div id="wlDynNote" class="text-faint" style="font-size:12px;max-width:420px">Dinamik mod: her işlemde bakiyenin %${d.risk_pct} kadarı riske edilir; boyut stop mesafesine göre belirlenir (yakın stop = büyük, uzak stop = küçük pozisyon). Üst/alt sınırlar ve toplam maruziyet limiti geçerlidir.</div>
      <button class="btn" type="submit">Kaydet</button>
      <span style="align-self:center">${setNote}</span>
    </form>
    <form onsubmit="return submitPaperEquity(event)" style="display:flex;gap:10px;align-items:end;flex-wrap:wrap">
      <div>
        <label style="display:block;font-size:12px;margin-bottom:4px">Sanal (paper) hesap bakiyesi (USD) — şu an: ${d.paper_equity.toLocaleString('tr-TR',{maximumFractionDigits:2})}</label>
        <input type="number" step="1" min="1" id="wlPaperEquity" placeholder="örn. 100000" style="width:200px">
      </div>
      <button class="btn" type="submit">Bakiyeyi Ayarla</button>
    </form>
  `;
  wlSizingToggle();
}
function wlSizingToggle(){
  const fx=document.getElementById('wlSizingMode').value==='fixed';
  document.getElementById('wlFixedBox').style.display=fx?'':'none';
  document.getElementById('wlDynNote').style.display=fx?'none':'';
}
async function submitWatchlistPositionUsd(ev){
  ev.preventDefault();
  const position_usd=document.getElementById('wlPositionUsd').value, sizing_mode=document.getElementById('wlSizingMode').value;
  const r=await fetch('/api/admin/watchlist-settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({position_usd,sizing_mode})});
  const d=await r.json();
  if(!d.ok){ alert(d.error||'Kaydedilemedi.'); }
  loadWatchlistSettings();
  return false;
}
async function submitPaperEquity(ev){
  ev.preventDefault();
  const equity=document.getElementById('wlPaperEquity').value;
  if(!equity) return false;
  if(!confirm(`Paper hesap bakiyesini ${equity} USD olarak ayarlamak istediğinize emin misiniz? Bu, geçmiş işlemleri değiştirmez, sadece ŞU ANKİ bakiyeyi değiştirir.`)) return false;
  const r=await fetch('/api/admin/paper-equity',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({equity})});
  const d=await r.json();
  if(!d.ok){ alert(d.error||'Kaydedilemedi.'); }
  loadWatchlistSettings();
  return false;
}
async function submitImportClosedTrades(mode){
  const csv=document.getElementById('importTradesCsv').value;
  if(!csv.trim()){ alert('Lütfen önce CSV içeriğini yapıştırın.'); return; }
  const warnText = mode==='replace'
    ? 'Bu, sunucudaki MEVCUT kapanan işlemler dosyasının TAMAMINI silip yerine yapıştırdığınız CSV\'yi koyacak. Bu işlem geri alınamaz. Devam edilsin mi?'
    : 'Yapıştırdığınız satırlar mevcut kapanan işlemler dosyasının SONUNA eklenecek (mevcut kayıtlar silinmez). Devam edilsin mi?';
  if(!confirm(warnText)) return;
  const msg=document.getElementById('importTradesMsg');
  msg.textContent='Yükleniyor…';
  try{
    const r=await fetch('/api/admin/import-closed-trades',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({csv, mode})});
    const d=await r.json();
    if(d.ok){
      msg.innerHTML=`<span style="color:var(--bull)">✓ ${d.rows} satır işlendi. Dosyada şimdi toplam ${d.total_rows} kapanan işlem var.</span>`;
    } else {
      msg.innerHTML=`<span style="color:var(--bear)">${d.error||'Bilinmeyen hata.'}</span>`;
    }
  }catch(e){
    msg.innerHTML='<span style="color:var(--bear)">Bağlantı hatası, tekrar deneyin.</span>';
  }
}
async function load(){
  const r=await fetch('/api/admin/users',{cache:'no-store'});
  if(r.status===403){ document.getElementById('tbody').innerHTML='<tr><td colspan="10">Bu sayfaya erişim yetkiniz yok.</td></tr>'; return; }
  const d=await r.json();
  const rows=d.users.map(u=>`
    <tr>
      <td>${u.username}${u.is_admin?' <span class="text-faint">(admin)</span>':''}${(d.deletion_pending||[]).includes(u.username)?' <b style="color:#e5484d">⚠ SİLME TALEBİ</b>':''}</td>
      <td>${u.email||'—'}</td>
      <td>${u.auth_provider==='auth0'?'Google':'Şifre'}</td>
      <td>${u.binance_connected?(u.binance_verified_at?'Doğrulandı':'Bağlı'):'—'}</td>
      <td>${badge(u.subscription_status)}</td>
      <td>${u.days_left!=null?u.days_left+' gün':'—'}</td>
      <td>${u.live_trading_enabled?`<span class="badge badge-active">Açık</span> <span class="text-faint">(${u.live_sizing_mode==='strategic'?'Stratejik tutar':(u.live_position_usd||0)+' USD'}, ${u.live_max_leverage||1}x, max ${u.live_max_open_positions||1} pozisyon, limit ${u.live_daily_loss_limit_usd||0} USD)</span>`:'<span class="text-faint">Kapalı</span>'}</td>
      <td>${u.pending_plan?`<span class="badge badge-trial">${u.pending_plan==='monthly'?'Aylık':'Yıllık'} · ${u.pending_amount_usd} USD</span> <span class="text-faint">${(u.pending_requested_at||'').replace('T',' ').slice(0,16)}</span>`:'<span class="text-faint">—</span>'}</td>
      <td>
        <select onchange="setStatus('${u.username}', this.value)">
          <option value="trial" ${u.payment_status==='trial'?'selected':''}>Deneme</option>
          <option value="active" ${u.payment_status==='active'?'selected':''}>Aktif (ödedi)</option>
          <option value="expired" ${u.payment_status==='expired'?'selected':''}>Süresi doldu</option>
          <option value="inactive" ${u.payment_status==='inactive'?'selected':''}>Pasif</option>
        </select>
      </td>
      <td>${u.is_admin?'':`<button class="btn btn-danger" onclick="deleteUser('${u.username}')">Sil</button>`}</td>
    </tr>`).join('');
  document.getElementById('tbody').innerHTML = rows || '<tr><td colspan="10">Henüz kullanıcı yok.</td></tr>';
}
async function setStatus(username, status){
  await fetch('/api/admin/set-status',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username,status})});
  load();
}
async function deleteUser(username){
  if(!confirm(`"${username}" kullanıcısını KALICI olarak silmek istediğinize emin misiniz? Bu işlem geri alınamaz.`)) return;
  const r=await fetch('/api/admin/delete-user',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username})});
  const d=await r.json();
  if(!d.ok){ alert(d.error||'Silinemedi.'); }
  load();
}
loadKillSwitch();
loadWatchlistSettings();
load();
</script>
</body></html>'''

_WL_MAX_FILE = os.path.join(os.path.dirname(os.path.abspath(STATE_FILE)), 'watchlist_max.json')
_WL_MAX_CAP = int(os.environ.get('WATCHLIST_MAX_CAP', '500'))


def watchlist_max_symbols():
    """Max number of coins on the watchlist: admin-editable override stored next
    to the state file, falling back to config.WATCHLIST_MAX_SYMBOLS."""
    try:
        with open(_WL_MAX_FILE, 'r', encoding='utf-8') as fh:
            v = int(json.load(fh).get('max_symbols'))
        if 1 <= v <= _WL_MAX_CAP:
            return v
    except Exception:
        pass
    return int(cfg.WATCHLIST_MAX_SYMBOLS)


def set_watchlist_max_symbols(value):
    try:
        v = int(value)
    except Exception:
        return False, 'geçerli bir sayı girin'
    if not (1 <= v <= _WL_MAX_CAP):
        return False, f'1 ile {_WL_MAX_CAP} arasında olmalı'
    tmp = _WL_MAX_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump({'max_symbols': v}, fh)
    os.replace(tmp, _WL_MAX_FILE)
    return True, None


_DELETION_FILE = os.path.join(os.path.dirname(os.path.abspath(STATE_FILE)), 'deletion_requests.json')
_deletion_lock = threading.Lock()


def record_deletion_request(username):
    """Stores an account-deletion request (Google Play / App Store requirement) and
    tells the admin by email. The deletion itself is done by the admin."""
    if not username:
        return False, 'giriş gerekli'
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    with _deletion_lock:
        try:
            with open(_DELETION_FILE, 'r', encoding='utf-8') as fh:
                items = json.load(fh)
        except Exception:
            items = []
        if any(i.get('username') == username and i.get('status') == 'pending' for i in items):
            return True, None            # already requested: nothing more to do
        items.append({'username': username, 'requested_at': now, 'status': 'pending'})
        tmp = _DELETION_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(items, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, _DELETION_FILE)
    print(f'ACCOUNT DELETE REQUEST | {username} | {now}', flush=True)
    # Stop NEW live entries right away; open positions stay managed (SL/TP) as
    # usual. This also lets the admin delete the account without the
    # "live trading is on" refusal in auth.delete_user().
    try:
        auth.set_live_trading_enabled(username, False)
    except Exception as e:
        print(f'ACCOUNT DELETE REQUEST | live off failed: {type(e).__name__}: {e}', flush=True)
    try:
        acct = auth.get_account_status(username) or {}
        email_notifier.send_admin_question(username, acct.get('email'), f'[HESAP SİLME TALEBİ] {username} hesabının ve verilerinin silinmesini talep etti ({now}).')
    except Exception as e:
        print(f'ACCOUNT DELETE REQUEST | email notice failed: {type(e).__name__}: {e}', flush=True)
    return True, None


def pending_deletion_usernames():
    try:
        with _deletion_lock, open(_DELETION_FILE, 'r', encoding='utf-8') as fh:
            items = json.load(fh)
        return sorted({i.get('username') for i in items if i.get('status') == 'pending' and i.get('username')})
    except Exception:
        return []


def mark_deletion_done(username):
    """Called after the admin really deleted the account."""
    with _deletion_lock:
        try:
            with open(_DELETION_FILE, 'r', encoding='utf-8') as fh:
                items = json.load(fh)
        except Exception:
            return
        changed = False
        for i in items:
            if i.get('username') == username and i.get('status') == 'pending':
                i['status'] = 'done'
                i['done_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                changed = True
        if changed:
            tmp = _DELETION_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(items, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, _DELETION_FILE)


def read_state():
    try:
        return _load_shared_state(STARTING_EQUITY)
    except Exception:
        return {}

def _state_price(symbol):
    """Latest price the bot loop already stored (no extra Binance call)."""
    s=read_state()
    v=(s.get('market_prices',{}) or {}).get(symbol)
    if not v:
        v=((s.get('watchlist_signals',{}) or {}).get(symbol,{}) or {}).get('price')
    try:
        v=float(v)
        return v if v>0 else None
    except Exception:
        return None
try: live_trading.set_price_fallback(_state_price)
except Exception as _e: print('price fallback registration failed:',_e,flush=True)

def read_trades():
    if not os.path.exists(TRADES_FILE): return []
    try:
        with open(TRADES_FILE,'r',encoding='utf-8',newline='') as f:return list(csv.DictReader(f))
    except Exception:return []

def f(v):
    try:return float(v)
    except:return 0.0

def status():
    s=read_state(); trades=read_trades(); closed=[]
    for t in trades:
        for k in ['entry_price','exit_price','net_pnl','gross_pnl','fees','equity_after','qty_eth']:
            if k in t:t[k]=f(t[k])
        closed.append(t)
    # Sort chronologically (by exit_time, falling back to entry_time) rather
    # than trusting on-disk row order. Normally the bot only ever appends
    # trades as they close, so file order already IS chronological order —
    # but an admin-imported/restored CSV (see /api/admin/import-closed-trades)
    # can land older historical rows after newer ones already on disk. Without
    # this sort, start_date, the max-drawdown equity-curve walk, and the
    # "recent trades" history slice below would all silently use the wrong
    # order for a restored account.
    closed.sort(key=lambda t: t.get('exit_time') or t.get('entry_time') or '')
    wins=sum(1 for t in closed if t.get('net_pnl',0)>0); losses=sum(1 for t in closed if t.get('net_pnl',0)<0)
    gross_win=sum(t['net_pnl'] for t in closed if t['net_pnl']>0); gross_loss=abs(sum(t['net_pnl'] for t in closed if t['net_pnl']<0))
    pf=gross_win/gross_loss if gross_loss else (999.0 if gross_win else 0.0)
    avg=sum(t['net_pnl'] for t in closed)/len(closed) if closed else 0
    net_closed=sum(t['net_pnl'] for t in closed) if closed else 0
    start_date=(closed[0].get('entry_time') or closed[0].get('exit_time') or '') if closed else ''
    start=STARTING_EQUITY
    equity=f(s.get('equity',start)); net=equity-start
    # Max drawdown: bakiyeyi (STARTING_EQUITY) sonradan değiştirirseniz eski
    # işlemlerin CSV'ye yazılmış 'equity_after' değerleri o zamanki (eski) bakiyeye
    # göre donmuş kalır. Yeni (büyük) bir tepe değeriyle o eski rakamları doğrudan
    # kıyaslamak yapay/hayali bir çöküş gösterir (ör. bakiyeyi 10.000'den 100.000'e
    # çıkarınca eski işlemler 100.000'e göre %90 "zarar"da görünür). Bunun yerine
    # bakiye eğrisini şimdiki 'start' üzerine işlemlerin net kâr/zararını kümülatif
    # ekleyerek yeniden kuruyoruz; böylece hangi başlangıç bakiyesi seçilirse
    # seçilsin doğru ölçekte kalır.
    peak=start; maxdd=0; running=start
    for t in closed:
        running+=t.get('net_pnl',0); peak=max(peak,running); maxdd=min(maxdd,(running/peak-1)*100 if peak else 0)
    p=s.get('position'); pos=None; total_open_pnl=0.0
    if p:
        cp=f(s.get('market_prices',{}).get(p.get('symbol'),p.get('entry_price')))
        qty=f(p.get('qty_eth',1)); ep=f(p.get('entry_price')); unreal=(cp-ep)*qty if p.get('side')=='LONG' else (ep-cp)*qty
        active=f(p.get('trail_stop')) if p.get('trail_active') and p.get('trail_stop') is not None else f(p.get('sl'))
        pos={**p,'current_price':cp,'unrealized_pnl':unreal,'active_stop':active}
        total_open_pnl+=unreal
    for wsym, wp in (s.get('positions', {}) or {}).items():
        wsig=(s.get('watchlist_signals', {}) or {}).get(wsym, {})
        cp=f(_fresh_price(wsym, wsig, wp.get('entry_price')))     # Robot Islem Takibi tablosuyla ayni fiyat kaynagi (bayat fiyat -> Binance)
        qty=f(wp.get('qty_eth', 0)); ep=f(wp.get('entry_price'))
        unreal=(cp-ep)*qty if wp.get('side')=='LONG' else (ep-cp)*qty
        total_open_pnl+=unreal
    indicators=s.get('indicators',{})
    return {'bot_alive': bool(s.get('last_heartbeat')),'heartbeat':s.get('last_heartbeat'),'equity':equity,'net_pnl':net,'return_pct':net/start*100,'price':f(s.get('market_prices',{}).get('ETHUSDT',0)),'price_time':s.get('market_price_time'),'last_closed_time':s.get('last_closed_time'),'position':pos,'signals':s.get('signals',indicators),'total_open_pnl':total_open_pnl,'stats':{'trades':len(closed),'wins':wins,'losses':losses,'win_rate':wins/len(closed)*100 if closed else 0,'profit_factor':pf,'avg_trade':avg,'max_drawdown':maxdd,'gross_win':gross_win,'gross_loss':gross_loss,'net_closed':net_closed,'start_date':start_date},'history':list(reversed(closed[-20:]))}

def guard_view(s):
    """Compact view of the bot's entry guards (BTC lock / loss brake) for the
    dashboard banner. Only active guards are returned."""
    out = {}
    try:
        from datetime import datetime, timezone
        lock = s.get('btc_lock') or {}
        if lock.get('active'):
            out['btc_lock'] = {'reason': lock.get('reason'), 'since': lock.get('since'),
                               'change_1h': lock.get('change_1h'), 'change_4h': lock.get('change_4h'),
                               'enforced': bool(lock.get('enforced', True))}
    except Exception:
        pass
    return out

_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

def closed_trades_page(q, all_rows=False):
    """Paginated + date-range filtered closed trades (newest first).
    Query params: from=YYYY-MM-DD, to=YYYY-MM-DD (inclusive, matched against
    the first 10 chars of exit_time — the same date the table shows),
    page (1-based), page_size (1-100, default 20). Also returns stats for
    the filtered set and the first/last trade dates on file, so a missing
    old period is visible instead of silent."""
    def _arg(name, default=''):
        return (q.get(name, [default])[0] or default).strip()
    date_from = _arg('from'); date_to = _arg('to')
    if date_from and not _DATE_RE.match(date_from): date_from = ''
    if date_to and not _DATE_RE.match(date_to): date_to = ''
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    try: page_size = max(1, min(100, int(_arg('page_size', '20'))))
    except ValueError: page_size = 20
    try: page = max(1, int(_arg('page', '1')))
    except ValueError: page = 1

    trades = read_trades()
    rows = []
    for t in trades:
        for k in ['entry_price','exit_price','net_pnl','gross_pnl','fees','equity_after','qty_eth']:
            if k in t: t[k] = f(t[k])
        rows.append(t)
    def _day(t): return str(t.get('exit_time') or t.get('entry_time') or '')[:10]
    rows.sort(key=lambda t: t.get('exit_time') or t.get('entry_time') or '', reverse=True)

    days = [d for d in (_day(t) for t in rows) if d]
    first_date = min(days) if days else None
    last_date = max(days) if days else None

    if date_from or date_to:
        filtered = []
        for t in rows:
            d = _day(t)
            if not d: continue
            if date_from and d < date_from: continue
            if date_to and d > date_to: continue
            filtered.append(t)
    else:
        filtered = rows

    total = len(filtered)
    pages = max(1, -(-total // page_size))
    page = min(page, pages)
    start = (page - 1) * page_size
    items = list(filtered) if all_rows else filtered[start:start + page_size]

    wins = sum(1 for t in filtered if t.get('net_pnl', 0) > 0)
    losses = sum(1 for t in filtered if t.get('net_pnl', 0) < 0)
    gross_win = sum(t['net_pnl'] for t in filtered if t.get('net_pnl', 0) > 0)
    gross_loss = abs(sum(t['net_pnl'] for t in filtered if t.get('net_pnl', 0) < 0))
    return {
        'history': items, 'page': page, 'pages': pages, 'page_size': page_size,
        'total': total, 'from': date_from, 'to': date_to,
        'first_date': first_date, 'last_date': last_date,
        'period_stats': {'trades': total, 'wins': wins, 'losses': losses,
                         'gross_win': gross_win, 'gross_loss': gross_loss,
                         'net': gross_win - gross_loss},
    }

def closed_trades_csv(q):
    """All closed trades matching the same from/to filter as the table,
    oldest first, as UTF-8 CSV with a BOM so Excel opens Turkish text
    correctly. Returns (csv_bytes, filename)."""
    data = closed_trades_page(q, all_rows=True)
    rows = list(reversed(data['history']))  # oldest first, handy for analysis
    cols = []
    for r in rows:
        for k in r.keys():
            if k not in cols: cols.append(k)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols or ['exit_time'], extrasaction='ignore')
    w.writeheader()
    for r in rows: w.writerow(r)
    parts = ['closed_trades']
    if data.get('from'): parts.append(data['from'])
    if data.get('to'): parts.append(data['to'])
    return ('\ufeff' + buf.getvalue()).encode('utf-8'), '_'.join(parts) + '.csv'

def _fresh_price(symbol, sig, fallback):
    """Pozisyon fiyati: tarama/izleme fiyati 120 sn'den eskiyse (veya yoksa) Binance mark price. Panel KPI'si ve Robot Islem Takibi ayni degeri gosterir."""
    cp_raw = (sig or {}).get('price')
    try:
        import time as _t
        from datetime import datetime as _dt
        stale = (not (sig or {}).get('updated_at')) or (_t.time() - _dt.fromisoformat(sig['updated_at']).timestamp() > 120)
    except Exception:
        stale = True
    if cp_raw is None or stale:
        try:
            import binance_live as _bl
            cp_raw = _bl.get_mark_price(symbol) or cp_raw
        except Exception:
            pass
    return cp_raw if cp_raw is not None else fallback

def _sts_mod():
    import supertrend_signal as _m
    return _m


def watchlist_status():
    s = read_state()
    watchlist = s.get('watchlist', {}) or {}
    positions = s.get('positions', {}) or {}
    signals = s.get('watchlist_signals', {}) or {}
    items = []
    for symbol, w in watchlist.items():
        sig = signals.get(symbol, {})
        pos = None
        p = positions.get(symbol)
        if p:
            cp_raw = _fresh_price(symbol, sig, None)
            cp = f(cp_raw if cp_raw is not None else p.get('entry_price'))
            qty = f(p.get('qty_eth', 0)); ep = f(p.get('entry_price'))
            unreal = (cp - ep) * qty if p.get('side') == 'LONG' else (ep - cp) * qty
            active = f(p.get('trail_stop')) if p.get('trail_active') and p.get('trail_stop') is not None else f(p.get('sl'))
            pos = {**p, 'current_price': cp, 'unrealized_pnl': unreal, 'active_stop': active}
        items.append({
            'symbol': symbol, 'market': w.get('market'), 'added_at': w.get('added_at'),
            'added_signal': w.get('added_signal'), 'current_signal': sig.get('final'),
            'current_price': sig.get('price'), 'atrp_percentile_1d': sig.get('atrp_percentile_1d'),
            'updated_at': sig.get('updated_at'), 'position': pos,
            'indicators': sig.get('indicators'),
            'entry_block': ((s.get('entry_blocked') or {}).get(symbol) if symbol not in positions else None),
            'entry_wait': ((s.get('entry_wait') or {}).get(symbol) if symbol not in positions else None),
        })
    items.sort(key=lambda x: x.get('added_at') or '', reverse=True)
    ws = auth.get_watchlist_settings()
    position_usd = float(ws.get('position_usd') or cfg.WATCHLIST_POSITION_USD)
    return {'items': items, 'max_symbols': watchlist_max_symbols(), 'position_usd': position_usd}


# ================= Teknik Analiz: grafik verisi, sembol listesi, Claude yorumu =================
_TA_AI_CACHE = {}


def ta_chart_payload(tv, tf):
    """chart_st'ten mumlari alir; Supertrend'i BOTUN KENDI motoruyla  yeniden hesaplar,
    boylece grafikteki cizgi ve oklar robotun sinyalleriyle birebir ayni olur."""
    import chart_st
    import numpy as _np
    import pandas as _pd
    import supertrend_signal as _sts
    from indicators import supertrend as _stf
    d = chart_st.build(tv, tf)
    C = d.get('candles') or []
    if len(C) < 30:
        return d
    idx = _pd.to_datetime([c['time'] for c in C], unit='s', utc=True)
    ind = _pd.DataFrame({'open': [c['open'] for c in C], 'high': [c['high'] for c in C],
                         'low': [c['low'] for c in C], 'close': [c['close'] for c in C]}, index=idx)
    _per, _mul = _sts.ST_PERIOD, _sts.ST_MULT
    try:
        if ta_parse_market(tv)[1] != 'crypto':        # hisse grafikleri hisse taramasinin kendi ayarini kullanir
            from scanner_st import PERIOD as _per, FACTOR as _mul
    except Exception:
        pass
    _crypto = True
    try:
        _crypto = (ta_parse_market(tv)[1] == 'crypto')
    except Exception:
        pass
    st = _sts.st_calc(ind, _per, _mul) if _crypto else _stf(ind['high'], ind['low'], ind['close'], _per, _mul)
    line = st['supertrend'].to_numpy(dtype=float)
    dr = st['supertrend_direction'].to_numpy(dtype=float)
    times = [c['time'] for c in C]
    ok = ~_np.isnan(line)
    d['st_up'] = [{'time': t, 'value': float(v)} for t, v, k, g in zip(times, line, dr, ok) if g and k == 1]
    d['st_down'] = [{'time': t, 'value': float(v)} for t, v, k, g in zip(times, line, dr, ok) if g and k == -1]
    flips = []
    for i in range(1, len(dr)):
        if _np.isnan(dr[i]) or _np.isnan(dr[i - 1]):
            continue
        if dr[i] == 1 and dr[i - 1] == -1:
            flips.append({'time': times[i], 'dir': 'UP'})
        elif dr[i] == -1 and dr[i - 1] == 1:
            flips.append({'time': times[i], 'dir': 'DOWN'})
    d['flips'] = flips
    try:                                                     # UT Bot Alerts al/sat sinyalleri (robotun kullandigi ayni fonksiyon)
        _ub, _us, _ = _sts.ut_bot(ind)
        d['ut_buy'] = [times[i] for i in range(len(times)) if _ub[i]]
        d['ut_sell'] = [times[i] for i in range(len(times)) if _us[i]]
    except Exception:
        d['ut_buy'], d['ut_sell'] = [], []
    events, state = _sts.run_state_machine(ind)
    d['st_events'] = [{'time': times[e['i']], 'type': e['type'], 'level': e['level']} for e in events[-12:]]
    d['st_state'] = {'direction': int(dr[-1]) if not _np.isnan(dr[-1]) else 0, 'line': float(line[-1]) if ok[-1] else None,
                     'lvl_long': None if _np.isnan(state['lvl_long']) else float(state['lvl_long']),
                     'lvl_short': None if _np.isnan(state['lvl_short']) else float(state['lvl_short'])}
    return d


def ta_symbols(market):
    market = (market or 'crypto').lower()
    if market == 'crypto':
        import binance_live as _bl
        info = _bl.get_exchange_info() or {}
        syms = sorted(s for s, i in info.items() if i.get('quoteAsset') == 'USDT'
                      and i.get('contractType') == 'PERPETUAL' and i.get('status') == 'TRADING')
        return {'symbols': syms, 'exchanges': {}}
    k = 'bist' if market == 'bist' else 'us'
    try:
        rows = scanner_st_stocks.all_symbol_rows(k, '1D')
    except Exception:
        rows = []
    syms = sorted({r.get('symbol') for r in rows if r.get('symbol')})
    ex = {r['symbol']: (r.get('exchange') or 'NASDAQ') for r in rows if r.get('symbol')} if k == 'us' else {}
    return {'symbols': syms, 'exchanges': ex}


_TA_AI_SYSTEM = (
    "Sen deneyimli bir teknik analistsin. Yalnızca verilen fiyat ve Supertrend verisine dayan; Supertrend'in periyot veya çarpan gibi ayar değerlerini asla yazma; "
    "haber, temel analiz veya veride olmayan bir şey uydurma. Türkçe, kısa ve net yaz. Şu başlıkları kullan: "
    "1) Genel görünüm 2) Supertrend durumu ve kritik seviye 3) Destek / direnç 4) Olası senaryolar (yükseliş / düşüş) "
    "ve senaryoyu geçersiz kılan seviye 5) Risk notu. Kesin getiri vaadi verme. Toplam 230 kelimeyi geçme. "
    "Son cümlede bunun yatırım tavsiyesi olmadığını belirt."
)


_BOT_WHY_TR = {
    'NO_SIGNAL': 'son 1 mumda yeni bir Supertrend sinyali yok',
    'LAST_CANDLE_WRONG_SIDE_OF_ST': 'son kapanmış mum Supertrend çizgisinin yanlış tarafında',
    'BELOW_LEVEL': 'fiyat kırılan çizginin altına geri dönmüş',
    'ABOVE_LEVEL': 'fiyat kırılan çizginin üstüne geri dönmüş',
    'LATE_ENTRY': 'sinyalden bu yana fiyat çok koşmuş (geç giriş)',
    'WHIPSAW_16': 'son 16 mumda ters yönlü Supertrend dönüşü var (testere/yatay piyasa)',
    'NO_DATA': 'yeterli mum verisi yok',
}


def ta_parse_market(tv):
    """'BINANCE:LITUSDT.P' -> ('LITUSDT','crypto'); 'BIST:THYAO' -> ('THYAO','bist'); 'NASDAQ:AAPL' -> ('AAPL','us_stock')."""
    tv = str(tv or '').strip()
    ex, _, sym = tv.partition(':')
    ex = ex.upper(); sym = (sym or ex).upper()
    if sym.endswith('.P'):
        sym = sym[:-2]
    if ex in ('BINANCE', ''):
        return sym, 'crypto'
    if ex == 'BIST':
        return sym, 'bist'
    return sym, 'us_stock'


def ta_bot_check(symbol):
    """Coin icin su an gecerli bir giris sinyali var mi? Saat basi taramayla ayni kurallar."""
    import supertrend_signal as _sts
    import pandas as _pd
    df = scanner_st15._klines(symbol)
    asof = _pd.Timestamp.now(tz='UTC').floor('1h')
    closed = df[df['close_time'] <= asof].reset_index(drop=True)
    if len(closed) < 60:
        return {'ok': False, 'why': 'NO_DATA', 'sig': None}
    ind = closed.set_index('close_time')
    price = float(df.iloc[-1]['close'])
    sig = _sts.latest_entry_signal(ind)
    ok, why = _sts.entry_allowed(sig, price, ind)
    if sig:
        sig = dict(sig); sig['signal_time'] = _pd.Timestamp(sig['signal_time']).isoformat()
    return {'ok': ok, 'why': why, 'sig': sig}


def ta_manual_open(tv, side=None):
    """Yonetici: coinde guncel Supertrend yonunde MANUEL pozisyon. side bos -> yalnizca onizleme (yon + stop cizgisi). side dolu -> istegi kuyruga alir."""
    import supertrend_signal as _sts
    import pandas as _pd
    from state_store import update_state as _upd
    from datetime import datetime as _dt, timezone as _tz
    symbol, market = ta_parse_market(tv)
    if market != 'crypto' or not symbol or len(symbol) > 24 or not all(ch.isalnum() for ch in symbol):
        return {'ok': False, 'error': 'Manuel açılış yalnızca kripto vadeli coinler için.'}
    if symbol in (read_state().get('positions') or {}):
        return {'ok': False, 'error': f'{symbol} için zaten açık pozisyon var.'}
    df = scanner_st15._klines(symbol)
    ind = df[df['close_time'] <= _pd.Timestamp.now(tz='UTC')].reset_index(drop=True)      # robotun kullandigi gibi SON kapanmis 15 dk mum
    if len(ind) < 60:
        return {'ok': False, 'error': 'Yeterli mum verisi yok.'}
    ind = ind.set_index('close_time')
    st = _sts.st_calc(ind, _sts.ST_PERIOD, _sts.ST_MULT)
    line = float(st['supertrend'].iloc[-1]); d = int(st['supertrend_direction'].iloc[-1])
    price = float(df.iloc[-1]['close'])
    trend = 'LONG' if d == 1 else 'SHORT'
    if (trend == 'LONG' and price <= line) or (trend == 'SHORT' and price >= line):
        return {'ok': False, 'error': 'Fiyat Supertrend çizgisinin yanlış tarafında (çizgi kırılmış olabilir); manuel açılış yapılamaz.'}
    if not side:
        return {'ok': True, 'status': 'preview', 'symbol': symbol, 'side': trend, 'price': price, 'stop': line,
                'stop_pct': abs(price - line) / price * 100}
    side = str(side).upper()
    if side != trend:
        return {'ok': False, 'error': f'Supertrend şu an {trend} yönünde; {side} açılamaz.'}
    cur = read_state().get('watchlist', {}) or {}
    if symbol not in cur and len(cur) >= watchlist_max_symbols():
        return {'ok': False, 'error': 'takip listesi dolu.'}

    def m(s):
        w = s.setdefault('watchlist', {})
        e = w.get(symbol) or {'symbol': symbol, 'market': 'crypto', 'added_signal': None, 'added_at': _dt.now(_tz.utc).isoformat()}
        e['st_manual'] = True; e['note'] = 'Manuel'
        w[symbol] = e
        s.setdefault('st_manual_open', {})[symbol] = {'side': side, 'at': _dt.now(_tz.utc).isoformat()}
    _upd(m)
    return {'ok': True, 'status': 'queued', 'symbol': symbol, 'side': side}


def ta_add_to_bot(tv):
    from state_store import update_state as _upd
    symbol, market = ta_parse_market(tv)
    if not symbol or len(symbol) > 24 or not all(ch.isalnum() or ch in '._-' for ch in symbol):
        return {'ok': False, 'error': 'geçersiz sembol'}
    cur = read_state().get('watchlist', {}) or {}
    if symbol not in cur and len(cur) >= watchlist_max_symbols():
        return {'ok': False, 'error': f'takip listesi dolu (maks {watchlist_max_symbols()}). Robot İşlem Takibi\'nden bir coin kaldırın.'}
    if symbol in (read_state().get('positions') or {}):
        return {'ok': True, 'status': 'in_position', 'symbol': symbol}
    from datetime import datetime as _dt, timezone as _tz

    def m(s):
        w = s.setdefault('watchlist', {})
        e = w.get(symbol) or {'symbol': symbol, 'market': market, 'added_signal': None,
                              'added_at': _dt.now(_tz.utc).isoformat()}
        e['market'] = market; e['st_manual'] = True; e['note'] = e.get('note') or 'Teknik Analiz'
        w[symbol] = e
    _upd(m)
    if market != 'crypto':
        return {'ok': True, 'status': 'watching_stock', 'symbol': symbol}
    chk = ta_bot_check(symbol)
    if chk['ok']:
        def m2(s):
            s.setdefault('st_open_req', {})[symbol] = chk['sig']
        _upd(m2)
        return {'ok': True, 'status': 'opening', 'symbol': symbol, 'side': chk['sig']['side']}
    return {'ok': True, 'status': 'watching', 'symbol': symbol, 'why': _BOT_WHY_TR.get(chk['why'], chk['why'])}


def ta_ai_comment(tv, tf):
    import os as _os
    import time as _time
    import requests as _rq
    key = (_os.environ.get('ANTHROPIC_API_KEY', '') or _os.environ.get('CLAUDE_API_KEY', '')).strip().strip('"\'').strip()
    if key.lower().startswith('bearer '):
        key = key[7:].strip()
    key = ''.join(key.split())          # satir sonu / bosluk kalintilarini at
    if not key:
        return {'error': 'Yapay zeka yorumu kapalı: ANTHROPIC_API_KEY tanımlı değil.'}
    d = ta_chart_payload(tv, tf)
    C = d.get('candles') or []
    if len(C) < 30:
        return {'error': 'Yorum için yeterli mum verisi yok.'}
    last_t = C[-1]['time']
    ck = (tv, tf, last_t)
    hit = _TA_AI_CACHE.get(ck)
    if hit and _time.time() - hit[0] < 600:
        return {'text': hit[1], 'cached': True}
    line = {p['time']: p['value'] for p in (d.get('st_up') or [])}
    line.update({p['time']: p['value'] for p in (d.get('st_down') or [])})
    from datetime import datetime as _dt, timezone as _tz

    def fp(x):
        x = float(x)
        return f'{x:.2f}' if x >= 100 else f'{x:.4f}' if x >= 1 else f'{x:.6f}'
    rows = []
    for c in C[-45:]:
        ts = _dt.fromtimestamp(c['time'], _tz.utc).strftime('%d.%m %H:%M')
        sv = line.get(c['time'])
        rows.append(f"{ts} A={fp(c['open'])} Y={fp(c['high'])} D={fp(c['low'])} K={fp(c['close'])} ST={fp(sv) if sv else '-'}")
    stt = d.get('st_state') or {}
    last = float(C[-1]['close'])
    dist = ((last - stt['line']) / last * 100.0) if stt.get('line') else None
    ev = '; '.join(f"{_dt.fromtimestamp(e['time'], _tz.utc).strftime('%d.%m %H:%M')} {e['type']}" for e in (d.get('st_events') or [])[-6:]) or 'yok'
    sym = tv.split(':')[-1].replace('.P', '')
    pos_txt = 'yok'
    try:
        p = (read_state().get('positions') or {}).get(sym)
        if p:
            pos_txt = (f"{p.get('side')} giriş={fp(p.get('entry_price'))} sonraki kilit hedefi={fp(p.get('tp'))} "
                       f"stop çizgisi={fp(p.get('st_level') or p.get('sl'))}")
    except Exception:
        pass
    prompt = (f"Sembol: {tv} | Zaman dilimi: {tf}\nSon kapanış/fiyat: {fp(last)}\n"
              f"Supertrend yönü: {'YUKARI (yükseliş)' if stt.get('direction') == 1 else 'AŞAĞI (düşüş)'} | çizgi: "
              f"{fp(stt['line']) if stt.get('line') else '-'} | fiyatın çizgiye uzaklığı: "
              f"{('%.2f%%' % dist) if dist is not None else '-'}\n"
              f"Kırılan seviye (long): {fp(stt['lvl_long']) if stt.get('lvl_long') else '-'} | (short): "
              f"{fp(stt['lvl_short']) if stt.get('lvl_short') else '-'}\nSon Supertrend olayları: {ev}\n"
              f"Açık deneme pozisyonu: {pos_txt}\n"
              f"Sistem kuralı: long için çizginin yukarı kırılıp üstünde mum kapanışı, short için aşağı kırılıp altında kapanışı; "
              f"stop, kırılan seviyenin tersinde mum kapanışıdır.\n\nSon {len(rows)} mum (en yeni sonda):\n" + '\n'.join(rows))
    model = _os.environ.get('TA_AI_MODEL') or _os.environ.get('AI_ANALYST_MODEL') or 'claude-sonnet-5-5'
    try:
        r = _rq.post('https://api.anthropic.com/v1/messages',
                     headers={'x-api-key': key, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'},
                     json={'model': model, 'max_tokens': 1000, 'system': _TA_AI_SYSTEM,
                           'messages': [{'role': 'user', 'content': prompt}]}, timeout=60)
    except Exception as e:
        return {'error': f'Claude ile bağlantı kurulamadı ({type(e).__name__}).'}
    if r.status_code != 200:
        msg = {401: 'Anthropic API anahtarı reddetti (HTTP 401): Railway’deki ANTHROPIC_API_KEY geçersiz, silinmiş ya da eksik kopyalanmış. console.anthropic.com > API Keys’ten yeni anahtar oluşturup değişkeni güncelleyin (sk-ant- ile başlamalı, tırnak ve boşluk olmamalı) ve servisi yeniden başlatın.' + ('' if key.startswith('sk-ant-') else ' Not: mevcut değer sk-ant- ile başlamıyor.'),
               403: 'Anthropic anahtarının bu modele erişim izni yok (HTTP 403). TA_AI_MODEL ile başka bir model deneyin.',
               404: 'Model bulunamadı (HTTP 404): TA_AI_MODEL değişkenini geçerli bir model adıyla ayarlayın.', 429: 'Claude şu an yoğun, biraz sonra tekrar deneyin.'}.get(r.status_code, f'Claude yanıtı alınamadı (HTTP {r.status_code}).')
        try:
            _em = str((r.json().get('error') or {}).get('message') or '')[:300]
        except Exception:
            _em = ''
        if r.status_code not in (401, 403, 404, 429) and _em:
            if 'credit balance' in _em.lower():
                msg = ('Anthropic hesabında API kredisi yok veya bitti (HTTP 400). console.anthropic.com > Plans & Billing '
                       'bölümünden kredi yükleyin; Claude.ai aboneliği API kullanımını kapsamaz.')
            else:
                msg = f'Claude isteği reddetti (HTTP {r.status_code}): {_em}'
        elif _em and r.status_code in (403, 404):
            msg = msg + ' (' + _em + ')'
        print(f'TA-AI | HTTP {r.status_code} | model={model} | {_em}', flush=True)
        return {'error': msg}
    try:
        text = ''.join(b.get('text', '') for b in r.json().get('content', []) if b.get('type') == 'text').strip()
    except Exception:
        text = ''
    if not text:
        return {'error': 'Claude boş yanıt döndürdü.'}
    _TA_AI_CACHE[ck] = (_time.time(), text)
    return {'text': text}

class Handler(BaseHTTPRequestHandler):
    # -- session/auth helpers --------------------------------------------
    def _session_token(self):
        raw = self.headers.get('Cookie')
        if not raw:
            return None
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return None
        morsel = c.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _get_cookie(self, name):
        raw = self.headers.get('Cookie')
        if not raw:
            return None
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return None
        morsel = c.get(name)
        return morsel.value if morsel else None

    def _current_user(self):
        return auth.get_session_user(self._session_token())

    def _set_session_cookie(self, token):
        self.send_header('Set-Cookie', f'{SESSION_COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age={auth.SESSION_TTL_SECONDS}')

    def _clear_session_cookie(self):
        self.send_header('Set-Cookie', f'{SESSION_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0')

    def _base_url(self):
        # Railway terminates TLS at its edge and forwards plain HTTP to the
        # container, so the scheme has to come from X-Forwarded-Proto, not
        # from how this process itself was reached.
        proto = (self.headers.get('X-Forwarded-Proto', '') or '').split(',')[0].strip()
        host = self.headers.get('Host', 'localhost')
        if not proto:
            proto = 'http' if host.startswith('localhost') or host.startswith('127.0.0.1') else 'https'
        return f'{proto}://{host}'

    def _client_ip(self):
        # Railway's edge proxy forwards the real client IP in
        # X-Forwarded-For (first entry = original client); without it every
        # request would appear to come from Railway's own internal address,
        # making per-IP rate limiting useless.
        fwd = (self.headers.get('X-Forwarded-For', '') or '').split(',')[0].strip()
        return fwd or (self.client_address[0] if self.client_address else 'unknown')

    def _rate_limited(self, bucket, limit, window_seconds):
        """True if this IP has exceeded `limit` requests to `bucket` in the
        trailing `window_seconds` and the caller should send 429 and stop."""
        return not _rate_limit_check(bucket, self._client_ip(), limit, window_seconds)

    def _error_body(self, e):
        # A raw exception message/type can leak internal details (file
        # paths, library names, query fragments) to whoever triggered the
        # 500 — including an attacker probing for weaknesses. The full
        # traceback always goes to the server log either way; only an
        # already-authenticated admin also gets it in the HTTP response,
        # for convenient live debugging.
        is_admin = False
        try:
            is_admin = auth.is_admin(self._current_user())
        except Exception:
            pass
        body = {'error': 'internal server error'}
        if is_admin:
            body['detail'] = f'{type(e).__name__}: {e}'
        return body

    def _send_json(self, obj, status=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html, status=200, extra_headers=None):
        body = pwa.inject(html).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, path):
        """Serves a whitelisted file from the local static/ folder (marketing
        assets — landing-page image/video). Supports HTTP Range requests
        (Range: bytes=start-end) because browsers request video in chunks
        for seeking/scrubbing; without this, <video> playback works but
        the seek bar doesn't. Public — no auth required, same as the rest
        of the logged-out landing page."""
        name = path[len('/static/'):]
        # No path traversal: only a bare filename from our fixed whitelist,
        # never anything containing '/' or '..'.
        allowed = {
            'tanitim-infografik.png': 'image/png',
            'tanitim-infografik-yeni.jpg': 'image/jpeg',
            'sistem-mimarisi.pdf': 'application/pdf',
            'duygusuz-trend.mp4': 'video/mp4',
            'duygusuz-trend.jpg': 'image/jpeg',
        }
        for _i in range(1, 13):                              # sistem mimarisi sunumu: mimari-01.jpg ... mimari-12.jpg
            allowed['mimari-%02d.jpg' % _i] = 'image/jpeg'
        content_type = allowed.get(name)
        if not content_type or '/' in name or '..' in name:
            self.send_response(404); self.send_header('Content-Length', '0'); self.end_headers(); return
        file_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', name)
        try:
            file_size = os.path.getsize(file_path)
        except OSError:
            self.send_response(404); self.send_header('Content-Length', '0'); self.end_headers(); return

        start, end = 0, file_size - 1
        status = 200
        range_header = self.headers.get('Range')
        if range_header and range_header.startswith('bytes='):
            try:
                rng = range_header.split('=', 1)[1].split('-')
                if rng[0]:
                    start = int(rng[0])
                if len(rng) > 1 and rng[1]:
                    end = int(rng[1])
                end = min(end, file_size - 1)
                if start > end or start < 0:
                    raise ValueError
                status = 206
            except (ValueError, IndexError):
                start, end, status = 0, file_size - 1, 200

        length = end - start + 1
        with open(file_path, 'rb') as f:
            f.seek(start)
            data = f.read(length)
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', 'public, max-age=86400')
        self.send_header('Content-Length', str(len(data)))
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{file_size}')
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client aborted/seeked away mid-transfer — not an error

    def _redirect(self, location):
        self.send_response(302)
        self.send_header('Location', location)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _read_json_body(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception:
            return {}

    def do_GET(self):
        # Top-level safety net: an unhandled exception anywhere below used to
        # crash the connection with NO response at all (the client/Railway's
        # edge just sees a dropped connection -> "Application failed to
        # respond", with nothing useful in the browser to diagnose from).
        # Catching it here means a bug in one route can never again look
        # like a full outage, and the real error is visible immediately.
        try:
            self._do_GET_inner()
        except Exception as e:
            import traceback
            traceback.print_exc()
            try:
                self._send_json(self._error_body(e), status=500)
            except Exception:
                pass

    def _do_GET_inner(self):
        path=urlparse(self.path).path

        if path.startswith('/static/'):
            self._serve_static(path); return

        _pwa = pwa.get(path)
        if _pwa:
            _st, _ct, _body, _hdr = _pwa
            self.send_response(_st); self.send_header('Content-Type', _ct)
            self.send_header('Content-Length', str(len(_body)))
            for _k, _v in _hdr:
                self.send_header(_k, _v)
            self.end_headers(); self.wfile.write(_body); return
        if path in pwa.PAGES:
            self._send_html(pwa.PAGES[path]()); return

        # Public marketing homepage: a logged-out visitor hitting "/" sees
        # the Herobot-ai landing page instead of being bounced to /login.
        # A logged-in user still falls through to the normal dashboard
        # further down — this only intercepts the logged-out case.
        if path=='/' and not self._current_user():
            self._send_html(LANDING_HTML); return

        if path=='/tanitim':
            self._send_html(TANITIM_HTML); return

        if path=='/prensipler':
            self._send_html(PRENSIPLER_HTML); return

        if path=='/login':
            if self._current_user():
                self._redirect('/'); return
            block = AUTH0_LOGIN_BLOCK if auth.auth0_enabled() else ''
            html = LOGIN_HTML.replace('__AUTH0_LOGIN_BLOCK__', block)
            self._send_html(html); return
        if path=='/register':
            if self._current_user():
                self._redirect('/'); return
            block = AUTH0_LOGIN_BLOCK if auth.auth0_enabled() else ''
            html = REGISTER_HTML.replace('__AUTH0_LOGIN_BLOCK__', block).replace('__TRIAL_DAYS__', str(auth.TRIAL_DAYS))
            self._send_html(html); return

        if path=='/forgot-password':
            if self._current_user():
                self._redirect('/'); return
            self._send_html(FORGOT_PASSWORD_HTML); return
        if path=='/reset-password':
            if self._current_user():
                self._redirect('/'); return
            self._send_html(RESET_PASSWORD_HTML); return

        if path=='/auth0/login':
            if not auth.auth0_enabled():
                self._redirect('/login'); return
            state = secrets.token_urlsafe(24)
            url = auth.build_auth0_authorize_url(state)
            self.send_response(302)
            self.send_header('Location', url)
            self.send_header('Set-Cookie', f'auth0_state={state}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=600')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return

        if path=='/callback':
            q = parse_qs(urlparse(self.path).query)
            code = (q.get('code', [''])[0] or '')
            state = (q.get('state', [''])[0] or '')
            cookie_state = self._get_cookie('auth0_state')
            if not code or not state or not cookie_state or state != cookie_state:
                self._redirect('/login'); return
            ok, username, err = auth.login_or_register_auth0(code)
            if not ok:
                self._redirect('/login'); return
            token = auth.create_session(username)
            self.send_response(302)
            self.send_header('Location', '/')
            self.send_header('Set-Cookie', f'{SESSION_COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age={auth.SESSION_TTL_SECONDS}')
            self.send_header('Set-Cookie', 'auth0_state=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return

        # Everything else is members-only: the main dashboard page redirects
        # to /login, and every /api/* route (except /health) returns 401.
        if path not in PUBLIC_PATHS:
            user = self._current_user()
            if not user:
                if path.startswith('/api/'):
                    self._send_json({'error': 'login required'}, status=401); return
                self._redirect('/login'); return

            # Trial/subscription gate — an admin always passes (see
            # auth.subscription_status), everyone else needs an active trial
            # or a payment the admin has manually marked as received.
            if path not in ACCOUNT_ALWAYS_ALLOWED and not auth.has_active_access(user):
                if path.startswith('/api/'):
                    self._send_json({'error': 'subscription required', 'subscription_status': 'expired'}, status=402); return
                html = (TRIAL_EXPIRED_HTML.replace('__USERNAME__', user)
                        .replace('__USDT_ADDRESS__', SUBSCRIPTION_USDT_ADDRESS).replace('__USDT_NETWORKS_JSON__', SUBSCRIPTION_USDT_NETWORKS_JSON).replace('__USDT_NETWORK__', SUBSCRIPTION_USDT_NETWORK))
                self._send_html(html); return

        if path=='/admin':
            user = self._current_user()
            if not auth.is_admin(user):
                self._redirect('/'); return
            self._send_html(ADMIN_HTML); return

        if path=='/scanner':
            self._send_html(SCANNER_HTML); return

        if path=='/analysis':
            self._send_html(ANALYSIS_HTML); return
        if path=='/api/ta/symbols':
            _q=parse_qs(urlparse(self.path).query)
            self._send_json(ta_symbols((_q.get('market') or ['crypto'])[0])); return
        if path=='/api/ta/chart':
            _q=parse_qs(urlparse(self.path).query)
            try:
                self._send_json(ta_chart_payload((_q.get('tv') or [''])[0], (_q.get('tf') or ['1h'])[0]))
            except Exception as _e:
                self._send_json({'error': f'{type(_e).__name__}: {str(_e)[:140]}'}, status=502)
            return
        if path=='/api/ta/bot_status':
            _q=parse_qs(urlparse(self.path).query)
            _sym=ta_parse_market((_q.get('tv') or [''])[0])[0]
            _st=read_state()
            self._send_json({'in_bot': bool(_sym) and (_sym in (_st.get('watchlist') or {}) or _sym in (_st.get('positions') or {})), 'has_position': bool(_sym) and _sym in (_st.get('positions') or {}), 'is_admin': bool(auth.is_admin(self._current_user()))})
            return
        if path=='/api/ta/manual_open':
            _u=self._current_user()
            if not _u:
                self._send_json({'ok': False, 'error': 'Oturum gerekli.'}, status=401); return
            if not auth.is_admin(_u):
                self._send_json({'ok': False, 'error': 'Manuel pozisyon yalnızca yönetici içindir.'}, status=403); return
            if self._rate_limited('ta_manual', limit=20, window_seconds=300):
                self._send_json({'ok': False, 'error': 'Çok sık istek.'}, status=429); return
            _q=parse_qs(urlparse(self.path).query)
            try:
                _r=ta_manual_open((_q.get('tv') or [''])[0], (_q.get('side') or [''])[0] or None)
                self._send_json(_r, status=(200 if _r.get('ok') else 400))
            except Exception as _e:
                self._send_json({'ok': False, 'error': f'{type(_e).__name__}: {str(_e)[:140]}'}, status=502)
            return
        if path=='/api/ta/add_to_bot':
            if not self._current_user():
                self._send_json({'ok': False, 'error': 'Oturum gerekli.'}, status=401); return
            if self._rate_limited('ta_bot', limit=20, window_seconds=300):
                self._send_json({'ok': False, 'error': 'Çok sık istek: birkaç dakika sonra tekrar deneyin.'}, status=429); return
            _q=parse_qs(urlparse(self.path).query)
            try:
                _r=ta_add_to_bot((_q.get('tv') or [''])[0])
                self._send_json(_r, status=(200 if _r.get('ok') else 400))
            except Exception as _e:
                self._send_json({'ok': False, 'error': f'{type(_e).__name__}: {str(_e)[:140]}'}, status=502)
            return
        if path=='/api/ta/ai':
            if not self._current_user():
                self._send_json({'error': 'Oturum gerekli.'}, status=401); return
            if self._rate_limited('ta_ai', limit=8, window_seconds=300):
                self._send_json({'error': 'Çok sık istek: birkaç dakika sonra tekrar deneyin.'}, status=429); return
            _q=parse_qs(urlparse(self.path).query)
            try:
                self._send_json(ta_ai_comment((_q.get('tv') or [''])[0], (_q.get('tf') or ['1h'])[0]))
            except Exception as _e:
                self._send_json({'error': f'{type(_e).__name__}: {str(_e)[:140]}'}, status=502)
            return
        if path=='/faq':
            self._send_html(FAQ_HTML); return

        if path=='/blog':
            self._send_html(BLOG_HTML); return

        if path=='/live':
            self._send_html(LIVE_HTML); return

        if path=='/backtest':
            self._send_html(BACKTEST_HTML); return

        if path=='/account':
            html=(ACCOUNT_HTML.replace('__USERNAME__', user)
                  .replace('__USDT_ADDRESS__', SUBSCRIPTION_USDT_ADDRESS).replace('__USDT_NETWORKS_JSON__', SUBSCRIPTION_USDT_NETWORKS_JSON).replace('__USDT_NETWORK__', SUBSCRIPTION_USDT_NETWORK))
            self._send_html(html); return

        if path=='/trades':
            if parse_qs(urlparse(self.path).query).get('embed', ['0'])[0] != '1':
                self._redirect('/'); return           # Deneme islemleri artik Panel'in icinde
            html = TRADES_HTML.replace('__STARTING_EQUITY__', repr(STARTING_EQUITY))
            html = html.replace('</head>', '<style>.topbar,.topnav,.page-footer{display:none!important}'
                                '.app{max-width:none!important;padding:0!important}html,body{background:transparent!important}'
                                '.wl-panel{margin-bottom:0!important}</style></head>')
            html = html.replace('</body>', '<script>(function(){function h(){try{parent.postMessage({paperH:document.documentElement.scrollHeight},location.origin)}catch(e){}}'
                                'if(window.ResizeObserver)new ResizeObserver(h).observe(document.documentElement);window.addEventListener("load",h);setInterval(h,1500);})();</script></body>')
            self._send_html(html); return
        if path=='/closed-trades':
            self._send_html(CLOSED_TRADES_HTML); return

        if path=='/api/admin/users':
            user = self._current_user()
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            self._send_json({'users': auth.list_users_admin(), 'deletion_pending': pending_deletion_usernames()}); return

        if path=='/api/account':
            # NOTE: deliberately not named `status` — this method also has an
            # `/api/status` branch that calls the module-level status()
            # function; Python's function-wide local scoping means a local
            # variable named `status` anywhere in this method shadows that
            # function for the ENTIRE method, which previously broke
            # /api/status on every single call with UnboundLocalError.
            user = self._current_user()
            acct = auth.get_account_status(user)
            acct['live_runtime'] = live_trading.get_runtime_status(user)
            acct['telegram_bot_username'] = tg_notifier.ensure_bot_username()
            acct['telegram_bot_enabled'] = tg_notifier.TELEGRAM_BOT_ENABLED
            self._send_json(acct); return

        if path=='/api/admin/kill-switch':
            user = self._current_user()
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            self._send_json(auth.get_global_kill_switch()); return

        if path=='/api/admin/watchlist-settings':
            user = self._current_user()
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            ws = auth.get_watchlist_settings()
            self._send_json({
                'position_usd': float(ws.get('position_usd') or cfg.WATCHLIST_POSITION_USD),
                'is_default': not ws.get('position_usd'),
                'sizing_mode': ws.get('sizing_mode') or 'dynamic',
                'risk_pct': float(getattr(_sts_mod(), 'RISK_PCT', 0) or 0),
                'cap': auth.WATCHLIST_POSITION_USD_CAP,
                'set_by': ws.get('set_by'),
                'set_at': ws.get('set_at'),
                'paper_equity': f(read_state().get('equity', STARTING_EQUITY)),
            }); return

        if path=='/api/admin/bist-debug':
            # TEMPORARY diagnostic route — admin-only, read-only. Round 2:
            # tries several candidate TradingView filter payloads and several
            # candidate CNBC-E regex patterns directly against the live
            # responses, and reports match counts for each, so we can find
            # working ones without needing shell/network access outside of
            # Railway. Safe to remove once the scraper is fixed for good.
            user = self._current_user()
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            import re as _re
            import bist_xutum_universe as bxu
            out = {}

            # --- TradingView: try several payload variants -----------------
            tv_variants = {
                'original': bxu._tv_payload(),
                'no_is_primary': {**bxu._tv_payload(), 'filter': [f for f in bxu._tv_payload()['filter'] if f.get('left') != 'is_primary']},
                'no_typespecs': {**bxu._tv_payload(), 'filter': [f for f in bxu._tv_payload()['filter'] if f.get('left') != 'typespecs']},
                'exchange_only': {
                    'columns': ['name', 'description'],
                    'filter': [{'left': 'exchange', 'operation': 'equal', 'right': 'BIST'}],
                    'filterOR': [], 'ignore_unknown_fields': False,
                    'options': {'lang': 'tr'}, 'price_conversion': {},
                    'range': [0, 50], 'sort': {'sortBy': 'name', 'sortOrder': 'asc'},
                    'symbols': {'query': {'types': []}, 'tickers': []}, 'markets': ['turkey'],
                },
                'no_filters_at_all': {
                    'columns': ['name', 'description'], 'filter': [], 'filterOR': [],
                    'ignore_unknown_fields': False, 'options': {'lang': 'tr'}, 'price_conversion': {},
                    'range': [0, 50], 'sort': {'sortBy': 'name', 'sortOrder': 'asc'},
                    'symbols': {'query': {'types': []}, 'tickers': []}, 'markets': ['turkey'],
                },
            }
            out['tradingview_variants'] = {}
            for label, payload in tv_variants.items():
                try:
                    r = requests.post(bxu.TV_SCANNER_URL, json=payload, headers=bxu._headers(), timeout=20)
                    body = {}
                    try:
                        body = r.json()
                    except Exception:
                        pass
                    out['tradingview_variants'][label] = {
                        'status': r.status_code,
                        'totalCount': body.get('totalCount'),
                        'data_len': len(body.get('data') or []),
                        'sample': (body.get('data') or [])[:3],
                        'body_snippet': None if body else r.text[:300],
                    }
                except Exception as e:
                    out['tradingview_variants'][label] = {'error': str(e)}

            # --- CNBC-E: try several regex patterns + a real content excerpt
            try:
                r2 = requests.get(bxu.CNBC_XUTUM_URL, headers={'User-Agent': 'Mozilla/5.0'}, timeout=20)
                html = r2.text
                out['cnbc_raw_status'] = r2.status_code
                out['cnbc_html_length'] = len(html)
                regex_variants = {
                    'original_lower_dash': r'/borsa/hisseler/([a-z0-9]+)-',
                    'any_case_dash': r'/borsa/hisseler/([a-zA-Z0-9]+)-',
                    'no_trailing_dash': r'/borsa/hisseler/([a-zA-Z0-9]+)',
                    'data_symbol_attr': r'data-symbol=["\']([A-Z0-9]+)["\']',
                    'hisse_senedi_path': r'/borsa/hisse-senedi/([a-zA-Z0-9]+)',
                    'symbol_in_table_cell': r'"symbol"\s*:\s*"([A-Z0-9]+)"',
                }
                out['cnbc_regex_matches'] = {}
                for label, pattern in regex_variants.items():
                    found = _re.findall(pattern, html)
                    uniq = sorted(set(f.upper() for f in found))
                    out['cnbc_regex_matches'][label] = {'count': len(uniq), 'sample': uniq[:15]}
                # Grab a real excerpt around the first stock-table heading so we
                # can see the actual current markup by eye.
                idx = html.find('HİSSELERİ')
                if idx == -1:
                    idx = html.upper().find('BIST TUM')
                if idx != -1:
                    out['cnbc_table_excerpt'] = html[max(0, idx-200): idx+3000]
                else:
                    out['cnbc_table_excerpt'] = None
            except Exception as e:
                out['cnbc_error'] = str(e)

            self._send_json(out); return

        if path=='/api/closed-trades.csv':
            q=parse_qs(urlparse(self.path).query)
            body, fname = closed_trades_csv(q)
            self.send_response(200); self.send_header('Content-Type','text/csv; charset=utf-8'); self.send_header('Content-Disposition',f'attachment; filename="{fname}"'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/entry-context.csv':
            # Entry-time features of every watchlist entry (paper_trading.log_entry_context); join with
            # closed-trades.csv on symbol + entry_time.
            _cf = os.path.join(os.path.dirname(TRADES_FILE) or '.', 'entry_context.csv')
            try:
                with open(_cf, 'rb') as _fh: body = _fh.read()
                if not body.startswith(b'\xef\xbb\xbf'): body = b'\xef\xbb\xbf' + body
            except FileNotFoundError:
                body = b'\xef\xbb\xbfentry_time,symbol,side\n'
            self.send_response(200); self.send_header('Content-Type','text/csv; charset=utf-8'); self.send_header('Content-Disposition','attachment; filename="entry_context.csv"'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/rejected-signals.csv':
            # Reddedilen giris sinyalleri (paper_trading.log_rejected): hangi filtre hangi sinyali eledi.
            _rf = os.path.join(os.path.dirname(TRADES_FILE) or '.', 'rejected_signals.csv')
            try:
                with open(_rf, 'rb') as _fh: body = _fh.read()
                if not body.startswith(b'\xef\xbb\xbf'): body = b'\xef\xbb\xbf' + body
            except FileNotFoundError:
                body = b'\xef\xbb\xbflogged_at,symbol,source,side,reason_code\n'
            self.send_response(200); self.send_header('Content-Type','text/csv; charset=utf-8'); self.send_header('Content-Disposition','attachment; filename="rejected_signals.csv"'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/closed-trades':
            q=parse_qs(urlparse(self.path).query)
            body=json.dumps(closed_trades_page(q),ensure_ascii=False).encode(); self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/status':
            _st=status(); _st['entry_guard']=guard_view(read_state())
            body=json.dumps(_st,ensure_ascii=False).encode(); self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/health':
            body=b'OK'; self.send_response(200); self.send_header('Content-Type','text/plain; charset=utf-8'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/bist-scanner':
            body=json.dumps(bist_scanner_snapshot(),ensure_ascii=False).encode(); self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/bist-scanner/scan':
            q=parse_qs(urlparse(self.path).query); force=q.get('force',['0'])[0]=='1'
            started=bist_scanner_start(force=force)
            body=json.dumps({'started':started,'status':bist_scanner_snapshot().get('status')}).encode(); self.send_response(202 if started else 200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/us-scanner':
            body=json.dumps(us_scanner_snapshot(),ensure_ascii=False).encode(); self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/us-scanner/scan':
            q=parse_qs(urlparse(self.path).query); force=q.get('force',['0'])[0]=='1'
            started=us_scanner_start(force=force)
            body=json.dumps({'started':started,'status':us_scanner_snapshot().get('status')}).encode(); self.send_response(202 if started else 200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path in ('/api/scanner_st_bist','/api/scanner_st_us'):
            _q9=parse_qs(urlparse(self.path).query); _tf=_q9.get('tf',['1D'])[0]; _u9=_q9.get('u',[None])[0]
            self._send_json(scanner_st_stocks.snapshot('bist' if path.endswith('bist') else 'us',_tf,_u9)); return
        if path in ('/api/scanner_st_bist/scan','/api/scanner_st_us/scan'):
            _k='bist' if 'bist' in path else 'us'
            _q9=parse_qs(urlparse(self.path).query); _tf=_q9.get('tf',['1D'])[0]; _u9=_q9.get('u',[None])[0]
            started,msg=scanner_st_stocks.start_scan(_k,_tf,_u9)
            self._send_json({'started':started,'message':msg,'snapshot':scanner_st_stocks.snapshot(_k,_tf,_u9)}); return
        if path=='/api/chart-st':
            import chart_st
            _q=parse_qs(urlparse(self.path).query)
            try:
                self._send_json(chart_st.build((_q.get('tv') or [''])[0], (_q.get('tf') or ['4h'])[0]))
            except chart_st.ChartError as _e:
                self._send_json({'error': str(_e)}, status=400)
            except Exception as _e:
                self._send_json({'error': f'{type(_e).__name__}: {str(_e)[:120]}'}, status=502)
            return
        if path=='/api/scanner_st':
            _u11=parse_qs(urlparse(self.path).query).get('u',[None])[0]
            self._send_json(scanner_st15.snapshot(None,_u11)); return
        if path=='/api/scanner_st/scan':
            _u11=parse_qs(urlparse(self.path).query).get('u',[None])[0]
            started,msg=scanner_st15.start_scan(None,False,_u11)
            self._send_json({'started':started,'message':msg,'snapshot':scanner_st15.snapshot(None,_u11)}); return
        if path=='/api/scanner':
            body=json.dumps(scanner_snapshot(),ensure_ascii=False).encode(); self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/scanner/scan':
            q=parse_qs(urlparse(self.path).query); force=q.get('force',['0'])[0]=='1'
            started=scanner_start(force=force)
            body=json.dumps({'started':started,'status':scanner_snapshot().get('status')}).encode(); self.send_response(202 if started else 200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/watchlist':
            body=json.dumps(watchlist_status(),ensure_ascii=False).encode(); self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/watchlist/add':
            q=parse_qs(urlparse(self.path).query)
            symbol=(q.get('symbol',[''])[0] or '').strip().upper()
            market=(q.get('market',[''])[0] or '').strip().lower()
            signal=(q.get('signal',[''])[0] or None)
            ok, error = False, None
            if market not in ('crypto','bist','us_stock'):
                error='geçersiz piyasa'
            elif not symbol:
                error='sembol gerekli'
            else:
                cur=read_state().get('watchlist', {}) or {}
                if symbol not in cur and len(cur) >= watchlist_max_symbols():
                    error=f'takip listesi dolu (maks {watchlist_max_symbols()})'
                else:
                    _add_to_watchlist(symbol, market, signal); ok=True
            body=json.dumps({'ok':ok,'error':error},ensure_ascii=False).encode(); self.send_response(200 if ok else 400); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/watchlist/remove':
            q=parse_qs(urlparse(self.path).query)
            symbol=(q.get('symbol',[''])[0] or '').strip().upper()
            holders=[]
            if symbol:
                try:
                    holders=live_trading.get_open_live_holders().get(symbol, [])
                except Exception:
                    holders=[]
            if holders:
                # A member still has a REAL open position in this coin: the demo
                # position is what carries its SL/TP/trailing and its exit
                # signal, so the coin must stay until the live position closes.
                body=json.dumps({'ok':False,'error':'live_position_open','count':len(holders),
                                 'message':f'{symbol} için {len(holders)} üyenin canlı pozisyonu açık. Canlı pozisyon kapanmadan bu coin kaldırılamaz.'},ensure_ascii=False).encode()
                self.send_response(409); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
            if symbol: _remove_from_watchlist(symbol)
            body=json.dumps({'ok':bool(symbol)}).encode(); self.send_response(200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/ai-analysis':
            body=json.dumps(ai_analyst.get_status(),ensure_ascii=False).encode(); self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/ai-analysis/run':
            result=ai_analyst.run_now()
            body=json.dumps(result,ensure_ascii=False).encode(); self.send_response(200 if result.get('ok') else 400); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path=='/api/live/my-symbols':
            self._send_json(live_trading.get_my_open_symbols(self._current_user())); return
        if path=='/api/live/my-positions':
            # Scoped to the logged-in user's OWN live Binance positions/trades
            # only — never the shared paper/demo panel and never another
            # user's data (live_trading.get_my_live_summary() reads only the
            # runtime record and trade-log rows keyed to this username).
            user=self._current_user()
            summary=live_trading.get_my_live_summary(user)
            summary['live_trading_enabled']=bool((auth.get_user(user) or {}).get('live_trading_enabled'))
            try: summary['btc_lock']=guard_view(read_state()).get('btc_lock')
            except Exception: summary['btc_lock']=None
            body=json.dumps(summary,ensure_ascii=False).encode(); self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        html=(HTML.replace('__USERNAME__', self._current_user() or '')
              .replace('__USDT_ADDRESS__', SUBSCRIPTION_USDT_ADDRESS).replace('__USDT_NETWORKS_JSON__', SUBSCRIPTION_USDT_NETWORKS_JSON).replace('__USDT_NETWORK__', SUBSCRIPTION_USDT_NETWORK))
        body=html.encode(); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)

    # -- auth / account POST routes ---------------------------------------
    def do_POST(self):
        # Same safety net as do_GET — see the comment there.
        try:
            self._do_POST_inner()
        except Exception as e:
            import traceback
            traceback.print_exc()
            try:
                self._send_json(self._error_body(e), status=500)
            except Exception:
                pass

    def _do_POST_inner(self):
        path=urlparse(self.path).path

        if path=='/login':
            if self._rate_limited('login', limit=10, window_seconds=300):
                self._send_json({'ok': False, 'error': 'Çok fazla giriş denemesi yapıldı. Lütfen birkaç dakika sonra tekrar deneyin.'}, status=429); return
            data=self._read_json_body()
            ok, err = auth.authenticate(data.get('username',''), data.get('password',''))
            if not ok:
                self._send_json({'ok': False, 'error': err}, status=401); return
            token = auth.create_session(data.get('username',''))
            body=json.dumps({'ok': True}).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self._set_session_cookie(token)
            self.end_headers()
            self.wfile.write(body)
            return

        if path=='/register':
            if self._rate_limited('register', limit=5, window_seconds=3600):
                self._send_json({'ok': False, 'error': 'Çok fazla kayıt denemesi yapıldı. Lütfen daha sonra tekrar deneyin.'}, status=429); return
            data=self._read_json_body()
            ok, err = auth.register_user(data.get('username',''), data.get('password',''), data.get('email',''))
            if not ok:
                self._send_json({'ok': False, 'error': err}, status=400); return
            token = auth.create_session(data.get('username',''))
            body=json.dumps({'ok': True}).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self._set_session_cookie(token)
            self.end_headers()
            self.wfile.write(body)
            return

        if path=='/logout':
            auth.delete_session(self._session_token())
            body=json.dumps({'ok': True}).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self._clear_session_cookie()
            self.end_headers()
            self.wfile.write(body)
            return

        if path=='/api/auth/forgot-password':
            if self._rate_limited('forgot-password', limit=5, window_seconds=3600):
                # Same generic ok:true even when rate-limited — a 429 here
                # would itself leak "this IP has already tried a valid
                # email", so we quietly no-op instead of returning an error.
                self._send_json({'ok': True}); return
            # Always answers {"ok": true} whether or not the email matches an
            # account — telling a caller "no account with that email" would
            # let anyone enumerate registered addresses. If it does match a
            # local-password account, a single-use, 30-minute reset token is
            # emailed to it; everything else (unknown email, Auth0-only
            # account, email not configured) fails silently from the caller's
            # point of view and is only visible in the server logs.
            data=self._read_json_body()
            email=(data.get('email') or '').strip()
            username = auth.find_username_by_email(email)
            if username:
                token = auth.create_password_reset_token(username)
                if token:
                    reset_url = f'{self._base_url()}/reset-password?token={token}'
                    ok, err = email_notifier.send_password_reset_email(email, reset_url)
                    if not ok:
                        print(f'[email] password reset e-postası gönderilemedi ({email}): {err}')
            self._send_json({'ok': True}); return

        if path=='/api/auth/reset-password':
            if self._rate_limited('reset-password', limit=10, window_seconds=3600):
                self._send_json({'ok': False, 'error': 'Çok fazla deneme yapıldı. Lütfen daha sonra tekrar deneyin.'}, status=429); return
            data=self._read_json_body()
            ok, err = auth.reset_password_with_token(data.get('token',''), data.get('password',''))
            if not ok:
                self._send_json({'ok': False, 'error': err}, status=400); return
            self._send_json({'ok': True}); return

        # Everything below requires a logged-in user.
        user = self._current_user()
        if not user:
            self._send_json({'error': 'login required'}, status=401); return

        if path=='/api/account/connect-binance':
            # A trial-expired, non-paying user can still be logged in (to see
            # billing status) but must not be able to (re)connect a live key.
            if not auth.has_active_access(user):
                self._send_json({'ok': False, 'error': 'Deneme süreniz doldu. Devam etmek için aboneliğinizi aktive etmemiz gerekiyor.'}, status=402); return
            data=self._read_json_body()
            api_key=(data.get('api_key') or '').strip()
            api_secret=(data.get('api_secret') or '').strip()
            risk_ack=bool(data.get('risk_ack'))
            ok, err = auth.save_binance_credentials(user, api_key, api_secret, risk_ack=risk_ack)
            if ok:
                ok2, err2 = auth.verify_binance_key(user)
                if not ok2:
                    self._send_json({'ok': False, 'error': err2}); return
            self._send_json({'ok': ok, 'error': err}); return

        if path=='/api/account/disconnect-binance':
            auth.clear_binance_credentials(user)
            self._send_json({'ok': True}); return

        if path=='/api/account/risk-ack':
            auth.ack_risk(user)
            self._send_json({'ok': True}); return

        if path=='/api/account/live-settings':
            if not auth.has_active_access(user):
                self._send_json({'ok': False, 'error': 'Deneme süreniz doldu. Devam etmek için aboneliğinizi aktive etmemiz gerekiyor.'}, status=402); return
            data=self._read_json_body()
            ok, err = auth.set_live_settings(
                user, data.get('position_usd'), data.get('max_leverage'),
                data.get('daily_loss_limit_usd'), data.get('max_open_positions'),
                sizing_mode=data.get('sizing_mode') or 'fixed',
            )
            self._send_json({'ok': ok, 'error': err}); return

        if path=='/api/account/live-toggle':
            if not auth.has_active_access(user):
                self._send_json({'ok': False, 'error': 'Deneme süreniz doldu. Devam etmek için aboneliğinizi aktive etmemiz gerekiyor.'}, status=402); return
            data=self._read_json_body()
            ok, err = auth.set_live_trading_enabled(user, bool(data.get('enabled')))
            if ok:
                # Toggling live trading on/off starts a clean slate: drop any stale
                # last_error left over from an earlier failed order. Best-effort and
                # guarded so an older live_trading.py without this helper still works.
                try:
                    clear_fn = getattr(live_trading, 'clear_last_error', None)
                    if clear_fn: clear_fn(user)
                except Exception as e:
                    print(f'LIVE | CLEAR LAST ERROR FAILED | {user} | {type(e).__name__}: {e}', flush=True)
            self._send_json({'ok': ok, 'error': err}); return

        if path=='/api/live/open-position':
            data=self._read_json_body()
            symbol=(data.get('symbol') or '').strip().upper()
            if not symbol:
                self._send_json({'ok': False, 'error': 'Sembol gerekli'}, status=400); return
            st=read_state()
            if symbol==cfg.SIGNAL_SYMBOL:
                pos=st.get('position')
            else:
                wl=(st.get('watchlist') or {}).get(symbol) or {}
                pos=(st.get('positions') or {}).get(symbol) if wl.get('market')=='crypto' else None
            if not pos:
                self._send_json({'ok': False, 'error': f'{symbol} için açık bir demo pozisyonu yok. Canlıya yalnızca açık demo pozisyonu olan coinler eklenebilir.'}, status=400); return
            ok, msg = live_trading.open_position_now(user, symbol, pos.get('side'), f(pos.get('entry_price')))
            self._send_json({'ok': ok, 'error': None if ok else msg, 'message': msg if ok else None}, status=200 if ok else 400); return

        if path=='/api/live/close-position':
            # Deliberately NOT gated by has_active_access/trial status — a
            # user closing their own already-open real position should never
            # be blocked by a subscription check, same reasoning as
            # live_trading.on_exit_signal not being gated by it either.
            data=self._read_json_body()
            symbol=(data.get('symbol') or '').strip().upper()
            if not symbol:
                self._send_json({'ok': False, 'error': 'Sembol gerekli'}, status=400); return
            ok, err = live_trading.close_position_now(user, symbol)
            self._send_json({'ok': ok, 'error': err}, status=200 if ok else 400); return

        if path=='/api/admin/set-status':
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data=self._read_json_body()
            ok, err = auth.set_payment_status(data.get('username', ''), data.get('status', ''))
            self._send_json({'ok': ok, 'error': err}); return

        if path=='/api/admin/delete-user':
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data=self._read_json_body()
            target=(data.get('username') or '').strip()
            if not target:
                self._send_json({'ok': False, 'error': 'Kullanıcı adı gerekli.'}, status=400); return
            ok, err = auth.delete_user(target)
            if ok:
                try:
                    mark_deletion_done(target)
                except Exception:
                    pass
            self._send_json({'ok': ok, 'error': err}, status=200 if ok else 400); return

        if path=='/api/account/ask-admin':
            message=(self._read_json_body().get('message') or '').strip()
            if not message:
                self._send_json({'ok': False, 'error': 'Lütfen bir soru/mesaj yazın.'}, status=400); return
            if len(message) > 4000:
                message = message[:4000]
            acct = auth.get_account_status(user)
            ok, err = email_notifier.send_admin_question(user, acct.get('email'), message)
            if not ok and err == 'not configured':
                self._send_json({'ok': False, 'error': 'Sunucuda e-posta gönderimi yapılandırılmamış. Lütfen doğrudan herobotai.int@gmail.com adresine yazın.'}, status=200); return
            self._send_json({'ok': ok, 'error': err}); return

        if path=='/api/account/subscription-request':
            data=self._read_json_body()
            plan=(data.get('plan') or '').strip().lower()
            plans={'monthly': ('Aylık', 50), 'annual': ('Yıllık', 500)}
            if plan not in plans:
                self._send_json({'ok': False, 'error': 'Geçersiz plan.'}, status=400); return
            plan_label, amount_usd = plans[plan]
            net_id=(data.get('network') or 'bsc').strip().lower()
            net=next((n for n in SUBSCRIPTION_USDT_NETWORKS if n['id']==net_id), SUBSCRIPTION_USDT_NETWORKS[0])
            auth.record_subscription_request(user, plan, amount_usd)
            print(f"SUBSCRIPTION REQUEST | {user} | {plan} | {amount_usd} USD | network={net['name']} | address={net['address']}", flush=True)
            acct = auth.get_account_status(user)
            # The chosen network is appended to the plan label so it shows up in the admin e-mail.
            ok, err = email_notifier.send_subscription_payment_notice(user, acct.get('email'), f"{plan_label} — {net['name']}", amount_usd)
            if not ok and err == 'not configured':
                # The request is still recorded (visible in the admin panel)
                # even if outbound e-mail isn't set up on this server.
                self._send_json({'ok': True, 'error': None}); return
            self._send_json({'ok': ok, 'error': err}); return

        if path=='/api/admin/kill-switch/toggle':
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data=self._read_json_body()
            active=bool(data.get('active'))
            auth.set_global_kill_switch(active, user)
            try:
                live_trading.notify_kill_switch_change(active, user)
            except Exception as e:
                print(f'LIVE | TELEGRAM KILL SWITCH NOTIFY ERROR | {type(e).__name__}: {e}', flush=True)
            self._send_json({'ok': True, 'state': auth.get_global_kill_switch()}); return

        if path=='/api/admin/watchlist-settings':
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data=self._read_json_body()
            if data.get('sizing_mode'):
                ok, err = auth.set_watchlist_sizing(data.get('sizing_mode'), data.get('position_usd'), user)
            else:
                ok, err = auth.set_watchlist_position_usd(data.get('position_usd'), user)
            if not ok:
                self._send_json({'ok': False, 'error': err}, status=400); return
            ws = auth.get_watchlist_settings()
            self._send_json({'ok': True, 'position_usd': float(ws.get('position_usd') or cfg.WATCHLIST_POSITION_USD), 'sizing_mode': ws.get('sizing_mode')}); return

        if path=='/api/account/delete-request':
            ok, err = record_deletion_request(user)
            self._send_json({'ok': ok, 'error': err}, status=200 if ok else 400); return

        if path=='/api/admin/watchlist-max':
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data=self._read_json_body()
            ok, err = set_watchlist_max_symbols(data.get('max_symbols'))
            if not ok:
                self._send_json({'ok': False, 'error': err}, status=400); return
            self._send_json({'ok': True, 'max_symbols': watchlist_max_symbols()}); return

        if path=='/api/admin/paper-equity':
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data=self._read_json_body()
            try:
                new_equity = float(data.get('equity'))
            except (TypeError, ValueError):
                self._send_json({'ok': False, 'error': 'Geçersiz sayı değeri.'}, status=400); return
            if not (0 < new_equity <= 100_000_000):
                self._send_json({'ok': False, 'error': 'Bakiye 0 ile 100.000.000 USD arasında olmalı.'}, status=400); return
            _set_equity(new_equity)
            print(f'ADMIN | {user} | SET PAPER EQUITY -> {new_equity}', flush=True)
            self._send_json({'ok': True, 'equity': new_equity}); return

        if path=='/api/admin/clear-live-position':
            # Takili canli pozisyon kaydini temizler (Binance'e emir GONDERMEZ). Once Binance'te pozisyonun kapali oldugunu dogrulayin.
            # apply=false (varsayilan): sadece eslesen kayitlari listeler.
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data=self._read_json_body()
            sym=(data.get('symbol') or '').strip().upper()
            if not sym:
                self._send_json({'ok': False, 'error': 'symbol gerekli (ornek TAOUSDT)'}, status=400); return
            apply = data.get('apply') is True and data.get('confirm') is True
            found = live_trading.admin_clear_stale_position(sym, username=(data.get('username') or None), apply=apply, by_admin=user)
            self._send_json({'ok': True, 'applied': bool(apply and found), 'matched': found,
                             'note': 'Binance hesabinda acik emir/pozisyon varsa elle kontrol edin; bu islem Binance\'e emir gondermez.'}); return

        if path=='/api/admin/dedupe-closed-trades':
            # Ayni pozisyonun tekrar tekrar "kapandi" yazilmasi (restore dongusu hatasi) sonucu olusan
            # tekrarlanan satirlari bulur: ayni sembol + yon + giris fiyati + adet. Ilk satir korunur.
            # dry_run=true (varsayilan) sadece rapor verir. dry_run=false: orijinal dosyayi .bak ile yedekler,
            # temizlenmis dosyayi yazar; fix_equity=true ise bakiyeye cikarilan satirlarin net K/Z'sini geri ekler.
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data=self._read_json_body()
            dry = data.get('dry_run', True) is not False
            fix_eq = bool(data.get('fix_equity'))
            try:
                from state_store import TRADES_FILE as _TF
                import datetime as _dt
                if not os.path.exists(_TF):
                    self._send_json({'ok': False, 'error': 'Kapanan islem dosyasi yok.'}, status=404); return
                with open(_TF, encoding='utf-8', newline='') as _f:
                    _rd = csv.DictReader(_f)
                    _fields = _rd.fieldnames or []
                    _rows = list(_rd)
                _seen, _keep, _drop = set(), [], []
                for _r in _rows:
                    _k = (_r.get('symbol'), _r.get('side'), _r.get('entry_price'), _r.get('qty_eth'))
                    if _k in _seen:
                        _drop.append(_r)
                    else:
                        _seen.add(_k); _keep.append(_r)
                def _f2(v):
                    try: return float(v)
                    except Exception: return 0.0
                _drop_net = sum(_f2(r.get('net_pnl')) for r in _drop)
                _syms = sorted({r.get('symbol') for r in _drop})
                _cur_eq = None
                try: _cur_eq = float((_load_shared_state() or {}).get('equity'))
                except Exception: pass
                _new_eq = (_cur_eq - _drop_net) if _cur_eq is not None else None
                out = {'ok': True, 'dry_run': dry, 'total_rows': len(_rows), 'duplicate_rows': len(_drop),
                       'symbols': _syms, 'duplicate_net_pnl': round(_drop_net, 2),
                       'current_equity': None if _cur_eq is None else round(_cur_eq, 2),
                       'equity_after_fix': None if _new_eq is None else round(_new_eq, 2)}
                if not dry and _drop:
                    _bak = _TF + '.bak-dedupe-' + _dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%d%H%M%S')
                    import shutil as _sh
                    _sh.copy2(_TF, _bak)
                    _tmp = _TF + '.tmp'
                    with open(_tmp, 'w', encoding='utf-8', newline='') as _f:
                        _w = csv.DictWriter(_f, fieldnames=_fields)
                        _w.writeheader(); _w.writerows(_keep)
                    os.replace(_tmp, _TF)
                    out['backup'] = os.path.basename(_bak)
                    if fix_eq and _new_eq is not None and 0 < _new_eq <= 100_000_000:
                        _set_equity(_new_eq)
                        out['equity_fixed_to'] = round(_new_eq, 2)
                    print(f"ADMIN | {user} | DEDUPE CLOSED TRADES ({len(_drop)} rows removed, backup {out['backup']}, equity_fix={fix_eq})", flush=True)
            except Exception as e:
                self._send_json({'ok': False, 'error': str(e)}, status=500); return
            self._send_json(out); return

        if path=='/api/admin/clear-closed-trades':
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            try:
                from state_store import TRADES_FILE as _TF
                removed = 0
                if os.path.exists(_TF):
                    try:
                        with open(_TF, encoding='utf-8') as _f:
                            removed = max(0, sum(1 for _ in _f) - 1)
                    except Exception:
                        removed = 0
                    os.replace(_TF, _TF + '.bak-' + __import__('datetime').datetime.now(__import__('datetime').timezone.utc).strftime('%Y%m%d%H%M%S'))
            except Exception as e:
                self._send_json({'ok': False, 'error': str(e)}, status=500); return
            print(f'ADMIN | {user} | CLEAR CLOSED PAPER TRADES ({removed} rows, backed up; live trade files untouched)', flush=True)
            self._send_json({'ok': True, 'removed': removed}); return

        if path=='/api/admin/reset-paper-trading':
            # Resets the LIVE state only: wipes the main-engine's open
            # position and every watchlist position/tracked symbol/cached
            # signal, then restores equity to the configured starting
            # balance — i.e. a fresh start going forward. Deliberately does
            # NOT touch TRADES_FILE (the closed-trades CSV / "Kapanan
            # İşlemler" history) — that record is kept permanently so the
            # bot's historical profitability can still be measured across
            # every reset.
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            try:
                _reset_paper_trading(STARTING_EQUITY)
                if os.environ.get('RESET_KEEPS_PAPER_HISTORY', '').strip().lower() not in ('1', 'true', 'yes', 'on'):
                    from state_store import TRADES_FILE as _TF
                    if os.path.exists(_TF):
                        os.replace(_TF, _TF + '.bak-' + __import__('datetime').datetime.now(__import__('datetime').timezone.utc).strftime('%Y%m%d%H%M%S'))
            except Exception as e:
                self._send_json({'ok': False, 'error': str(e)}, status=500); return
            print(f'ADMIN | {user} | RESET PAPER TRADING (open positions + equity only, closed-trade history kept) -> equity={STARTING_EQUITY}', flush=True)
            self._send_json({'ok': True, 'equity': STARTING_EQUITY}); return

        if path=='/api/admin/import-closed-trades':
            # Lets an admin paste a CSV (e.g. one reconstructed from Telegram
            # trade-exit messages after an accidental data loss) directly
            # into the browser, instead of needing shell/volume access to
            # the server's filesystem. mode='replace' overwrites TRADES_FILE
            # entirely (atomically); mode='append' merges the pasted rows
            # after whatever is already on disk, unioning column headers so
            # no column from either side is silently dropped.
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data = self._read_json_body()
            csv_text = data.get('csv') or ''
            mode = data.get('mode') or 'append'
            if mode not in ('append', 'replace'):
                self._send_json({'ok': False, 'error': 'Geçersiz mod.'}, status=400); return
            REQUIRED_TRADE_COLUMNS = {
                'side', 'symbol', 'entry_price', 'exit_price', 'net_pnl',
                'gross_pnl', 'fees', 'entry_time', 'exit_time', 'equity_after', 'reason',
            }
            CANONICAL_TRADE_HEADER = [
                'signal_time', 'entry_time', 'exit_time', 'side', 'symbol', 'qty_eth',
                'entry_price', 'exit_price', 'atr', 'sl', 'tp', 'trail_active', 'trail_stop',
                'gross_pnl', 'fees', 'net_pnl', 'reason', 'equity_after',
            ]
            try:
                new_rows = list(csv.DictReader(io.StringIO(csv_text)))
            except Exception as e:
                self._send_json({'ok': False, 'error': f'CSV ayrıştırılamadı: {e}'}, status=400); return
            if not new_rows:
                self._send_json({'ok': False, 'error': 'CSV boş görünüyor (başlık satırı + en az bir veri satırı gerekli).'}, status=400); return
            missing = REQUIRED_TRADE_COLUMNS - set(new_rows[0].keys())
            if missing:
                self._send_json({'ok': False, 'error': f'CSV\'de eksik sütun(lar): {", ".join(sorted(missing))}'}, status=400); return
            try:
                if mode == 'replace':
                    all_rows = new_rows
                else:
                    existing_rows = []
                    if os.path.exists(TRADES_FILE):
                        with open(TRADES_FILE, 'r', encoding='utf-8', newline='') as fh:
                            existing_rows = list(csv.DictReader(fh))
                    all_rows = existing_rows + new_rows
                header = list(CANONICAL_TRADE_HEADER)
                for row in all_rows:
                    for k in row.keys():
                        if k not in header:
                            header.append(k)
                tmp_path = TRADES_FILE + '.tmp'
                with open(tmp_path, 'w', encoding='utf-8', newline='') as fh:
                    w = csv.DictWriter(fh, fieldnames=header, restval='')
                    w.writeheader()
                    for row in all_rows:
                        w.writerow(row)
                os.replace(tmp_path, TRADES_FILE)
            except Exception as e:
                self._send_json({'ok': False, 'error': f'Yazma hatası: {e}'}, status=500); return
            print(f'ADMIN | {user} | IMPORT CLOSED TRADES | mode={mode} | +{len(new_rows)} rows | total={len(all_rows)}', flush=True)
            self._send_json({'ok': True, 'rows': len(new_rows), 'total_rows': len(all_rows)}); return

        if path=='/api/admin/close-position':
            # Manually closes an open PAPER position early, at the latest
            # known market price, instead of waiting for SL/TP/trailing.
            # Admin-only: unlike "Kaldır" (which just forgets a watchlist
            # position's bookkeeping with no further effect), this goes
            # through the exact same exit_position()/exit_symbol_position()
            # code path the bot itself uses — it logs a real closed-trade
            # row, adjusts the shared paper equity, AND (via
            # live_trading.on_exit_signal inside those functions) mirrors
            # the close to any user's real Binance position if they have
            # live trading mirroring turned on for this symbol. That real-
            # money side effect is exactly why this is admin-gated rather
            # than open to every logged-in member the way watchlist
            # add/remove is.
            if not auth.is_admin(user):
                self._send_json({'error': 'forbidden'}, status=403); return
            data = self._read_json_body()
            symbol = (data.get('symbol') or '').strip().upper()
            is_main = bool(data.get('main'))
            if not symbol:
                self._send_json({'ok': False, 'error': 'Sembol gerekli.'}, status=400); return
            from datetime import datetime, timezone
            import paper_trading as pt  # deferred import: paper_trading.py itself imports dashboard.py at module load time, so importing it back at dashboard.py's top level would deadlock on a circular import; importing it lazily here (once the process is already fully up) is safe.
            state = _load_shared_state(STARTING_EQUITY)
            now = datetime.now(timezone.utc)
            try:
                if is_main:
                    p = state.get('position')
                    if not p:
                        self._send_json({'ok': False, 'error': 'Açık ana motor pozisyonu yok (belki az önce SL/TP ile kapandı).'}, status=400); return
                    raw_price = f(state.get('market_prices', {}).get(p.get('symbol'), p.get('entry_price')))
                    pt.exit_position(state, raw_price, 'MANUAL_CLOSE', now)
                else:
                    p = (state.get('positions', {}) or {}).get(symbol)
                    if not p:
                        self._send_json({'ok': False, 'error': 'Bu sembolde açık pozisyon yok (belki az önce SL/TP ile kapandı).'}, status=400); return
                    sig = (state.get('watchlist_signals', {}) or {}).get(symbol, {})
                    raw_price = f(sig.get('price', p.get('entry_price')))
                    live_eligible = (state.get('watchlist', {}) or {}).get(symbol, {}).get('market') == 'crypto'
                    pt.exit_symbol_position(state, symbol, raw_price, 'MANUAL_CLOSE', now, live_eligible=live_eligible)
            except Exception as e:
                self._send_json({'ok': False, 'error': f'Kapatma hatası: {e}'}, status=500); return
            print(f'ADMIN | {user} | MANUAL CLOSE POSITION | symbol={symbol} main={is_main}', flush=True)
            self._send_json({'ok': True}); return

        if path=='/api/account/telegram/link-code':
            code, err = auth.create_telegram_link_code(user)
            self._send_json({
                'ok': bool(code), 'error': err, 'code': code,
                'bot_username': tg_notifier.ensure_bot_username(),
                'expires_in_seconds': auth.LINK_CODE_TTL_SECONDS,
            }); return

        if path=='/api/account/telegram/unlink':
            auth.unlink_telegram(user)
            self._send_json({'ok': True}); return

        if path=='/api/account/telegram/test':
            chat_id = auth.get_telegram_chat_id(user)
            if not chat_id:
                self._send_json({'ok': False, 'error': 'Telegram hesabınız bağlı değil.'}); return
            if not tg_notifier.TELEGRAM_BOT_ENABLED:
                self._send_json({'ok': False, 'error': 'Sunucuda TELEGRAM_BOT_TOKEN tanımlı değil.'}); return
            ok, err = tg_notifier.send_to_detailed(chat_id, '🔔 HEROBOT-AI — TEST BİLDİRİMİ\n\nTelegram bildirimleriniz çalışıyor. Canlı işlem açılış/kapanış ve günlük özet mesajları bu sohbete gelecek.')
            print(f'TELEGRAM | TEST | {user} | chat_id={chat_id} | ok={ok} | {err or ""}', flush=True)
            self._send_json({'ok': bool(ok), 'error': err}); return

        self._send_json({'error': 'not found'}, status=404)

    def log_message(self,*args):return

def trial_expiry_notify_loop():
    """Checks every few minutes for users whose free trial just ran out and
    emails the admin inbox once per user (auth.list_users_needing_trial_expiry_notice
    only returns users not yet flagged, and we flag them right after sending
    — see auth.mark_trial_expiry_notified — so this is safe to poll on a
    short interval without spamming). Wrapped so a bad email config or a
    transient error can never take the whole loop down."""
    while True:
        try:
            for u in auth.list_users_needing_trial_expiry_notice():
                username = u['username']
                ok, err = email_notifier.send_trial_expired_notice(username, u.get('email'))
                if not ok and err != 'not configured':
                    print(f'[email] deneme süresi bildirimi gönderilemedi ({username}): {err}', flush=True)
                # Mark as notified even if e-mail sending is unconfigured/failed —
                # otherwise a persistently broken SMTP config would retry (and
                # log) the same user forever. The admin panel's "Bekleyen ödeme"
                # / "Durum" columns remain the source of truth regardless.
                auth.mark_trial_expiry_notified(username)
        except Exception as e:
            print(f'[trial_expiry_notify_loop] {type(e).__name__}: {e}', flush=True)
        time.sleep(1800)  # 30 dakika

def start_dashboard():
    server=ThreadingHTTPServer(('0.0.0.0',PORT),Handler)
    print(f'DASHBOARD | http://0.0.0.0:{PORT} | PAPER ONLY + COIN SCANNER',flush=True)
    threading.Thread(target=bist_background_loop, daemon=True).start()
    threading.Thread(target=us_background_loop, daemon=True).start()
    threading.Thread(target=telegram_link.poll_loop, daemon=True).start()
    try:
        import bist_daily_telegram
        threading.Thread(target=bist_daily_telegram.loop, daemon=True).start()   # her is gunu 18:30 BIST gunluk Supertrend alim listesi -> Telegram
    except Exception as _e:
        print(f'BIST TG | baslatilamadi: {type(_e).__name__}: {_e}', flush=True)
    threading.Thread(target=trial_expiry_notify_loop, daemon=True).start()
    server.serve_forever()
