#!/usr/bin/env python3
"""
Mail Checker - Telegram bot
  * single + bulk availability checks for @hi2.in / @telegmail.com   (engine.py)
  * free / premium plans, UPI QR payments with screenshot approval
  * admin panel, broadcast, bans, tokens, referrals, tasks
  * SQLite DB with automatic backups to a log channel + /restore
Everything is configured through environment variables - see .env.example
"""
import os
import sys
import json
import time
import threading
import re as _re
import html as _html
import queue as _queue
import sqlite3
import secrets as _secrets
import contextlib as _ctx
import datetime as _dt
from io import BytesIO
from urllib.parse import quote as _quote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
from concurrent.futures import ThreadPoolExecutor

try:
    import qrcode
except Exception:
    qrcode = None

import engine
from engine import check_hi2_email, SUPPORTED_DOMAINS

# ─────────────────────────── CONFIG (environment) ──────────────────────────
def _env_int(name, default=0):
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default

from dotenv import load_dotenv
load_dotenv()
BOT_TOKEN   = os.getenv("BOT_TOKEN", "").strip()
API_URL     = f"https://api.telegram.org/bot{BOT_TOKEN}"
OWNER_ID    = _env_int("OWNER_ID")                           # your numeric Telegram id (admin)
ADMIN_IDS   = [int(x) for x in _re.split(r"[,\s]+", os.getenv("ADMIN_IDS", "")) if x.strip().lstrip('-').isdigit()]
LOG_CHANNEL = _env_int("LOG_CHANNEL") or None                # e.g. -1001234567890 (bot must be admin there)
UPI_ID      = os.getenv("UPI_ID", "").strip()                # YOUR upi id - payments are disabled if empty
UPI_NAME    = os.getenv("UPI_NAME", "Premium")
DB_PATH     = os.getenv("DB_PATH", "checker.sqlite3")
EMOJI_FILE  = os.getenv("EMOJI_FILE", "emoji_ids.json")
USE_CUSTOM_EMOJI = os.getenv("USE_CUSTOM_EMOJI", "0") == "1"  # animated emojis need a bot that may use them

BOT_TITLE      = os.getenv("BOT_TITLE", "Hi2 Mail Checker")
CREDIT         = os.getenv("CREDIT", "")                     # optional footer line on menus
SUPPORT_HANDLE = os.getenv("SUPPORT_HANDLE", "")             # shown on rejected payments, e.g. @yourname
CHANNEL_URL    = os.getenv("CHANNEL_URL", "")                # "Updates" button (hidden if empty)
CHANNEL_HANDLE = os.getenv("CHANNEL_HANDLE", "")             # shown in bulk summary, e.g. @yourchannel

FREE_DAILY  = _env_int("FREE_DAILY", 40)      # free checks per day
BULK_MAX    = _env_int("BULK_MAX", 500)       # emails per bulk request
BULK_WORKERS = _env_int("BULK_WORKERS", 5)    # parallel checks inside one bulk request
CHUNK_SIZE          = 20    # emails per chunk (one message per chunk)
CHUNK_COOLDOWN      = 5     # seconds of cooldown after every chunk (free / premium)
LONG_COOLDOWN_EVERY = 60    # after every 60 mails ...
LONG_COOLDOWN       = 10    # ... cooldown of this many seconds instead (free / premium)
UNL_COOLDOWN_EVERY  = 100   # unlimited users: cooldown only after every 100 mails
UNL_COOLDOWN        = 10
BACKUP_EVERY = 30 * 60      # automatic database backup to the log channel (seconds)
MAX_PENDING = 3             # pending payment screenshots per user
REF_BONUS   = _env_int("REF_BONUS", 40)   # bonus checks per new user who joins via a referral link
PLANS = {             # key: name, checks/day (None = unlimited), days, price in INR
    'p100': {'name': 'Premium 100',       'limit': 100,  'days': 7, 'price': 21},
    'p200': {'name': 'Premium 200',       'limit': 200,  'days': 7, 'price': 31},
    'unl':  {'name': 'Premium Unlimited', 'limit': None, 'days': 7, 'price': 49},
}

# ── force-subscribe + join tasks (edit these lists to change the chats) ──
# The bot MUST be an admin in every chat below, otherwise Telegram will not tell it who has joined.
FORCE_SUB = [          # a user must be in ALL of these to use the bot (and for a referral to count)
    {'handle': '@ecochamber',      'kind': 'group'},
    {'handle': '@linksfromerebus', 'kind': 'channel'},
    {'handle': '@HitsfromHaze',    'kind': 'channel'},
]
# Auto-verified join tasks need the bot to be admin in each chat. Leave this empty and create tasks
# from the admin panel instead (Tasks -> Add Task): users send a screenshot and you approve it.
JOIN_TASKS = []        # [{'handle': '@chat', 'kind': 'group'|'channel', 'reward': 25}, ...]

# ── auto-reply in groups ──
GROUP_USER_COOLDOWN = 120    # seconds before the bot answers the same person again
GROUP_CHAT_COOLDOWN = 20     # seconds between any two auto-replies in one group
DEFAULT_TRIGGER_WORDS = ['hi2', 'fake mail', 'fakemail', 'telegmail']

SPINNER = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
spy28, reset = "\033[96m", "\033[0m"

def _credit():
    return ["", esc(CREDIT)] if CREDIT else []

# ─────────────────────────── UI KIT ────────────────────────────────────────
_SMALL_CAPS = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ")

def sc(text):
    """'free plan' -> 'Fʀᴇᴇ Pʟᴀɴ'. ACRONYMS, numbers, @names, /commands stay untouched."""
    def word(w):
        if any(c.isdigit() or c in "@/₹_<>&" for c in w) or (w.isupper() and len(w) > 1):
            return w
        m = _re.search(r"[A-Za-z]", w)
        if not m: return w
        i = m.end()
        return w[:i - 1] + w[i - 1].upper() + w[i:].translate(_SMALL_CAPS)
    return "".join(p if p.isspace() else word(p) for p in _re.split(r"(\s+)", text))

EMOJI = {
    "title": "✨", "star": "⭐", "camera": "📸", "bolt": "⚡", "user": "👤", "id": "🆔",
    "bot": "👾", "dev": "👨‍💻", "ok": "✅", "err": "❌", "warn": "⚠️", "time": "⏱",
    "pay": "💳", "box": "📦", "money": "💰", "calendar": "📅", "bell": "🔔", "ban": "🚫",
    "admin": "🛠", "mail": "✉️", "link": "🔗", "channel": "📢", "group": "👥",
    "stats": "📊", "lock": "🔒", "ghost": "👻", "home": "🏠", "bank": "🏦",
    "party": "🎉", "pin": "📝", "spin": "🌀",
}
DEFAULT_EMOJI_IDS = {
    "title": "5424972470023104089", "star": "5438496463044752972", "bolt": "5224607267797606837",
    "ok": "5206607081334906820", "err": "5210952531676504517", "warn": "5447644880824181073",
    "time": "5440621591387980068", "pay": "5444856076954520455", "box": "6046233639644042899",
    "money": "5278467510604160626", "calendar": "5413879192267805083", "bell": "5458603043203327669",
    "ban": "5260293700088511294", "admin": "5341715473882955310", "mail": "5253742260054409879",
    "link": "5271604874419647061", "channel": "5424818078833715060", "group": "5332724926216428039",
    "stats": "5231200819986047254", "lock": "5296369303661067030", "ghost": "5431609822288033666",
    "bank": "5332455502917949981", "party": "5276032951342088188", "pin": "5397782960512444700",
    "spin": "5375338737028841420",
}
EMOJI_IDS = {}
def load_emoji_ids():
    EMOJI_IDS.clear()
    if not USE_CUSTOM_EMOJI: return
    EMOJI_IDS.update(DEFAULT_EMOJI_IDS)
    try:
        with open(EMOJI_FILE, 'r', encoding='utf-8') as f:
            EMOJI_IDS.update({k: str(v) for k, v in json.load(f).items() if k in EMOJI})
    except Exception:
        pass
load_emoji_ids()

def E(name):
    """Emoji for HTML text (animated one when configured)."""
    fb = EMOJI.get(name, "•"); cid = EMOJI_IDS.get(name)
    return f'<tg-emoji emoji-id="{cid}">{fb}</tg-emoji>' if cid else fb
def P(name):
    """Plain emoji (used for channel logs)."""
    return EMOJI.get(name, "•")

def btn(text, emoji=None, style=None, **kw):
    """Inline button in the bot font. style: primary (blue) / success (green) / danger (red)."""
    b = {'text': sc(text), '_fb': EMOJI.get(emoji, '') if emoji else ''}
    cid = EMOJI_IDS.get(emoji) if emoji else None
    if cid: b['icon_custom_emoji_id'] = cid
    elif emoji: b['text'] = f"{EMOJI.get(emoji, '')} {b['text']}"
    if style: b['style'] = style
    b.update(kw)
    return b

def kb(*rows):
    return {'inline_keyboard': [list(r) for r in rows]}

def _mk(markup, plain=False):
    """Serialise a keyboard. plain=True drops animated icons / colours (fallback)."""
    if not markup: return None
    out = []
    for r in markup['inline_keyboard']:
        nr = []
        for b in r:
            b = dict(b); fb = b.pop('_fb', '')
            if plain:
                if b.pop('icon_custom_emoji_id', None) and fb: b['text'] = f"{fb} {b['text']}"
                b.pop('style', None)
            nr.append(b)
        out.append(nr)
    return json.dumps({'inline_keyboard': out})

SEP = "──────────────────"
def bq(t):   return f"<blockquote>{t}</blockquote>"
def head(emoji, title, tail=""): return f"{E(emoji)} <b>{sc(title)}</b>{tail}"
def row(emoji, label, value):    return f"{E(emoji)} <b>{sc(label)}</b> ➛ {value}"
def esc(v):  return _html.escape(str(v))

# ─────────────────────────── telegram plumbing ─────────────────────────────
_TG_EMO = _re.compile(r'<tg-emoji emoji-id="\d+">(.*?)</tg-emoji>', _re.S)
def _plainify(t): return _TG_EMO.sub(r'\1', t or '')

# One keep-alive connection pool for every Telegram call. Opening a new HTTPS connection per call
# (TLS handshake) was a big part of the lag; reusing connections removes it.
_SESS = requests.Session()
_SESS.mount('https://', requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=64, max_retries=0))
_BG = ThreadPoolExecutor(8)          # fire-and-forget work (message deletes, instant callback answers)

def _call(method, data=None, files=None, timeout=20):
    try:
        d = {k: v for k, v in (data or {}).items() if v is not None}
        r = _SESS.post(f"{API_URL}/{method}", data=d, files=files, timeout=timeout).json()
        ra = (r.get('parameters') or {}).get('retry_after') if not r.get('ok') else None
        if ra and int(ra) <= 5:                      # Telegram flood control: wait, then retry once
            time.sleep(int(ra) + 0.5)
            if files:                                # file handles can't be re-read safely
                return r
            r = _SESS.post(f"{API_URL}/{method}", data=d, files=files, timeout=timeout).json()
        return r
    except Exception:
        return {}

def _desc(r): return str(r.get('description', '')).lower()

_ANS, _ans_lock = {}, threading.Lock()      # callback ids already answered (Telegram accepts one answer each)

def answer_callback(cb_id, text=None, alert=False):
    """Answer a button press. Only the first answer per press is sent; later ones are ignored for free."""
    if not cb_id: return
    with _ans_lock:
        if cb_id in _ANS: return
        _ANS[cb_id] = time.time()
        if len(_ANS) > 4000:
            cut = time.time() - 120
            for k in [k for k, t in _ANS.items() if t < cut]: _ANS.pop(k, None)
    _call('answerCallbackQuery', {'callback_query_id': cb_id, 'text': text,
                                  'show_alert': 'true' if alert else None}, timeout=10)

def send_message(chat_id, text, parse_mode='HTML', reply_markup=None, **kw):
    d = {'chat_id': chat_id, 'text': text, 'parse_mode': parse_mode,
         'link_preview_options': json.dumps({'is_disabled': True})}
    d.update(kw)
    if reply_markup: d['reply_markup'] = _mk(reply_markup)
    r = _call('sendMessage', d)
    if not r.get('ok') and r.get('error_code') == 400:       # animated emoji / colour not accepted -> plain
        d['text'] = _plainify(text)
        if reply_markup: d['reply_markup'] = _mk(reply_markup, True)
        r2 = _call('sendMessage', d)
        if r2.get('ok'): r = r2
    return (r.get('result') or {}).get('message_id')

def _edit_raw(chat_id, message_id, text, reply_markup=None, parse_mode='HTML'):
    d = {'chat_id': chat_id, 'message_id': message_id, 'text': text, 'parse_mode': parse_mode,
         'link_preview_options': json.dumps({'is_disabled': True})}
    if reply_markup is not None: d['reply_markup'] = _mk(reply_markup)
    r = _call('editMessageText', d)
    if not r.get('ok') and r.get('error_code') == 400 and 'not modified' not in _desc(r):
        d['text'] = _plainify(text)
        if reply_markup is not None: d['reply_markup'] = _mk(reply_markup, True)
        r = _call('editMessageText', d)
    return r

def edit_message(chat_id, message_id, text, parse_mode='HTML', reply_markup=None):
    _edit_raw(chat_id, message_id, text, reply_markup, parse_mode)

def send_photo(chat_id, photo, caption, reply_markup=None):
    """photo = bytes (generated image) or a Telegram file_id."""
    def go(plain):
        d = {'chat_id': chat_id, 'caption': _plainify(caption) if plain else caption, 'parse_mode': 'HTML'}
        if reply_markup: d['reply_markup'] = _mk(reply_markup, plain)
        if isinstance(photo, (bytes, bytearray)):
            return _call('sendPhoto', d, files={'photo': ('upi_qr.png', bytes(photo))}, timeout=30)
        d['photo'] = photo
        return _call('sendPhoto', d, timeout=30)
    r = go(False)
    if not r.get('ok') and r.get('error_code') == 400: r = go(True)
    return (r.get('result') or {}).get('message_id')

def send_document(chat_id, filename, content, caption=''):
    if isinstance(content, str): content = content.encode('utf-8')
    return _call('sendDocument', {'chat_id': chat_id, 'caption': caption, 'parse_mode': 'HTML'},
                 files={'document': (filename, content)}, timeout=60)

def _del(chat_id, message_id):
    """Delete in the background: nobody should wait for a clean-up."""
    try: _BG.submit(_call, 'deleteMessage', {'chat_id': chat_id, 'message_id': message_id}, None, 10)
    except RuntimeError: pass

# ── auto-cleaning of messages that are no longer important ──
_TRASH, _PANEL, _CB, _LAST = {}, {}, {}, {}
_tl = threading.Lock()

def remember(chat_id, mid):
    if mid:
        with _tl: _TRASH.setdefault(chat_id, []).append(mid)
    return mid

def sweep(chat_id, keep=None):
    with _tl: ids = _TRASH.pop(chat_id, [])
    for m in ids:
        if m != keep: _del(chat_id, m)

def tidy(chat_id, mid):
    if mid: _del(chat_id, mid)

def tidy_last(chat_id):
    with _tl: mid = _LAST.pop(chat_id, None)
    if mid: _del(chat_id, mid)

def notice(chat_id, text, ttl=8, reply_markup=None):
    mid = send_message(chat_id, text, reply_markup=reply_markup)
    if mid:
        t = threading.Timer(ttl, _del, args=(chat_id, mid)); t.daemon = True; t.start()
    return mid

def show_panel(chat_id, text, markup):
    old = _PANEL.pop(chat_id, None)
    if old: _del(chat_id, old)
    mid = send_message(chat_id, text, reply_markup=markup)
    if mid: _PANEL[chat_id] = mid
    return mid

def safe_edit(cb, text, markup=None):
    """Edit the menu in place. A photo message (the QR) is replaced instead."""
    msg = cb.get('message') or {}; chat = msg.get('chat', {}).get('id'); mid = msg.get('message_id')
    if msg.get('photo'):
        _del(chat, mid)
        new = send_message(chat, text, reply_markup=markup)
        if new: _PANEL[chat] = new
        return
    r = _edit_raw(chat, mid, text, markup)
    if not r.get('ok') and 'not modified' not in _desc(r):
        new = send_message(chat, text, reply_markup=markup)
        if new: _PANEL[chat] = new

# ─────────────────────────── database ──────────────────────────────────────
@_ctx.contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=15); con.row_factory = sqlite3.Row
    try: con.execute("PRAGMA synchronous=NORMAL")      # safe with WAL, far fewer disk syncs per write
    except Exception: pass
    try:
        yield con; con.commit()
    except Exception:
        con.rollback(); raise
    finally:
        con.close()

def init_db():
    try:                                   # WAL: readers never wait for a writer (the API + the bot share this file)
        _c = sqlite3.connect(DB_PATH, timeout=15); _c.execute("PRAGMA journal_mode=WAL"); _c.close()
    except Exception as e: print(f"{spy28}[!] WAL not enabled: {e}{reset}")
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY, username TEXT, name TEXT,
            joined_at INTEGER NOT NULL, last_seen INTEGER NOT NULL,
            banned INTEGER NOT NULL DEFAULT 0, custom_limit INTEGER);
        CREATE TABLE IF NOT EXISTS premium(
            user_id INTEGER PRIMARY KEY, plan TEXT NOT NULL, expires_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS usage_daily(
            user_id INTEGER NOT NULL, day TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, day));
        CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, plan TEXT NOT NULL,
            days INTEGER NOT NULL, amount INTEGER NOT NULL, file_id TEXT,
            status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL, reviewed_at INTEGER);
        CREATE TABLE IF NOT EXISTS broadcasts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, sent INTEGER, failed INTEGER, created_at INTEGER);
        CREATE TABLE IF NOT EXISTS check_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, email TEXT NOT NULL,
            result TEXT NOT NULL, ts INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_check_log_ts ON check_log(ts);
        CREATE TABLE IF NOT EXISTS tokens(
            code TEXT PRIMARY KEY, checks INTEGER NOT NULL, max_uses INTEGER NOT NULL,
            used INTEGER NOT NULL DEFAULT 0, expires_at INTEGER, created_at INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS token_uses(
            code TEXT NOT NULL, user_id INTEGER NOT NULL, used_at INTEGER NOT NULL, PRIMARY KEY(code, user_id));
        CREATE TABLE IF NOT EXISTS tasks(
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL,
            reward INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS task_subs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            file_id TEXT, status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL, reviewed_at INTEGER);
        CREATE TABLE IF NOT EXISTS join_claims(
            user_id INTEGER NOT NULL, chat TEXT NOT NULL, reward INTEGER NOT NULL, ts INTEGER NOT NULL,
            PRIMARY KEY(user_id, chat));
        CREATE TABLE IF NOT EXISTS ban_notices(
            user_id INTEGER NOT NULL, chat TEXT NOT NULL, status TEXT NOT NULL, ts INTEGER NOT NULL,
            PRIMARY KEY(user_id, chat));
        CREATE TABLE IF NOT EXISTS group_settings(
            chat_id INTEGER PRIMARY KEY, title TEXT, enabled INTEGER NOT NULL DEFAULT 1, added_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS trigger_words(
            id INTEGER PRIMARY KEY AUTOINCREMENT, word TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS api_keys(
            user_id INTEGER PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL,
            created_at INTEGER NOT NULL, last_used INTEGER, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS api_usage(
            user_id INTEGER NOT NULL, day TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0,
            ok INTEGER NOT NULL DEFAULT 0, unknown INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id, day));
        """)
        try:        # every check is tagged with where it came from, so bot checks and API checks stay apart
            con.execute("ALTER TABLE check_log ADD COLUMN src TEXT NOT NULL DEFAULT 'bot'")
        except Exception: pass
        if not con.execute("SELECT 1 FROM settings WHERE key='words_seeded'").fetchone():
            for w in DEFAULT_TRIGGER_WORDS:        # seeded once, so words you delete never come back
                con.execute("INSERT OR IGNORE INTO trigger_words(word) VALUES(?)", (w,))
            con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('words_seeded','1')")
        for _col, _typ in (("bonus", "INTEGER NOT NULL DEFAULT 0"), ("bonus_used", "INTEGER NOT NULL DEFAULT 0"),
                           ("referred_by", "INTEGER"), ("ref_count", "INTEGER NOT NULL DEFAULT 0")):
            try: con.execute(f"ALTER TABLE users ADD COLUMN {_col} {_typ}")
            except Exception: pass
        try:        # referral is paid only after the new user joined every required chat
            con.execute("ALTER TABLE users ADD COLUMN ref_paid INTEGER NOT NULL DEFAULT 0")
            con.execute("UPDATE users SET ref_paid=1 WHERE referred_by IS NOT NULL")   # old referrals were paid already
        except Exception: pass

_IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
def _now():   return int(time.time())
def _today(): return _dt.datetime.now(_IST).strftime('%Y-%m-%d')
def _fmt(ts): return _dt.datetime.fromtimestamp(ts, _IST).strftime('%d %b %Y, %I:%M %p IST') if ts else '-'
def _dshort(ts): return _dt.datetime.fromtimestamp(ts, _IST).strftime('%d %b %Y')

def is_admin(uid): return bool(uid) and (uid == OWNER_ID or uid in ADMIN_IDS)

def get_user(uid):
    with db() as con: return con.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()

def is_banned(uid):
    r = get_user(uid); return bool(r and r['banned'])

def find_user(token):
    """@username (must have started the bot) or numeric id -> row / None"""
    token = token.strip()
    with db() as con:
        if token.lstrip('-').isdigit():
            return con.execute("SELECT * FROM users WHERE user_id=?", (int(token),)).fetchone()
        return con.execute("SELECT * FROM users WHERE lower(username)=?", (token.lstrip('@').lower(),)).fetchone()

def _label(r): return f"@{r['username']}" if r['username'] else (r['name'] or str(r['user_id']))

def _utag(uid, name='', username=''):
    n = esc(name or 'User'); u = f" (@{esc(username)})" if username else ''
    return f'<a href="tg://user?id={uid}">{n}</a>{u} <code>{uid}</code>'

def _utag_id(uid):
    r = get_user(uid)
    return _utag(uid, r['name'] if r else '', r['username'] if r else '')

def plan_info(uid):
    with db() as con: r = con.execute("SELECT plan,expires_at FROM premium WHERE user_id=?", (uid,)).fetchone()
    if r and r['expires_at'] > _now() and r['plan'] in PLANS: return r['plan'], r['expires_at']
    return None, 0

def user_limit(uid):
    """checks/day for this user. None = unlimited."""
    if is_admin(uid): return None
    key, _x = plan_info(uid)
    if key: return PLANS[key]['limit']
    r = get_user(uid)
    if r and r['custom_limit'] is not None: return r['custom_limit']
    return FREE_DAILY

def used_today(uid):
    with db() as con:
        r = con.execute("SELECT count FROM usage_daily WHERE user_id=? AND day=?", (uid, _today())).fetchone()
    return r['count'] if r else 0

def bonus_of(uid):
    r = get_user(uid)
    return int(r['bonus'] or 0) if r else 0

def remaining(uid):
    """daily checks left + bonus checks (redeem / referral / tasks). None = unlimited."""
    lim = user_limit(uid)
    return None if lim is None else max(0, lim - used_today(uid)) + bonus_of(uid)

def add_usage(uid, n=1):
    """Uses the daily allowance first, then the bonus balance."""
    if n <= 0: return
    lim = user_limit(uid); daily_part, bonus_part = n, 0
    if lim is not None:
        daily_part = min(n, max(0, lim - used_today(uid))); bonus_part = n - daily_part
    with db() as con:
        if daily_part:
            con.execute("INSERT INTO usage_daily(user_id,day,count) VALUES(?,?,?) "
                        "ON CONFLICT(user_id,day) DO UPDATE SET count=count+excluded.count", (uid, _today(), daily_part))
        if bonus_part:
            con.execute("UPDATE users SET bonus=MAX(0,COALESCE(bonus,0)-?), bonus_used=COALESCE(bonus_used,0)+? WHERE user_id=?",
                        (bonus_part, bonus_part, uid))

def total_checks(uid):
    with db() as con:
        n = con.execute("SELECT COALESCE(SUM(count),0) n FROM usage_daily WHERE user_id=?", (uid,)).fetchone()['n']
        r = con.execute("SELECT bonus_used FROM users WHERE user_id=?", (uid,)).fetchone()
    return n + (int(r['bonus_used'] or 0) if r else 0)

def grant(uid, key, days=None, extend=True):
    days = days or PLANS[key]['days']; base = _now()
    cur, exp = plan_info(uid)
    if extend and cur == key and exp > base: base = exp
    expiry = base + days * 86400
    with db() as con:
        con.execute("INSERT INTO premium(user_id,plan,expires_at) VALUES(?,?,?) "
                    "ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, expires_at=excluded.expires_at",
                    (uid, key, expiry))
    return expiry

def pending_payments(uid=None):
    with db() as con:
        if uid is None: return con.execute("SELECT COUNT(*) n FROM payments WHERE status='pending'").fetchone()['n']
        return con.execute("SELECT COUNT(*) n FROM payments WHERE user_id=? AND status='pending'", (uid,)).fetchone()['n']

# ─────────────────────────── channel logging queue + backups ───────────────
_LOGQ = _queue.Queue()
def log(text):
    if LOG_CHANNEL: _LOGQ.put(('m', text))
def log_photo(file_id, caption):
    if LOG_CHANNEL: _LOGQ.put(('p', file_id, caption))
def log_doc(name, content, caption='', pin=False):
    if LOG_CHANNEL: _LOGQ.put(('d', name, content, caption, pin))

_RESTORE = {'failed': False}      # True while a start-up restore failed: new backups are then NOT pinned over the good one

def _pin_backup(new_id):
    """Pin the newest backup and unpin the previous one. Old backups are never deleted, only unpinned."""
    if not new_id: return
    old = set()
    saved = setting_get('pinned_backup_id')
    if saved.isdigit(): old.add(int(saved))
    pm = (_call('getChat', {'chat_id': LOG_CHANNEL}, timeout=15).get('result') or {}).get('pinned_message') or {}
    if pm.get('message_id') and 'backup' in str((pm.get('document') or {}).get('file_name', '')).lower():
        old.add(pm['message_id'])                      # e.g. the one you pinned by hand
    old.discard(new_id)
    r = _call('pinChatMessage', {'chat_id': LOG_CHANNEL, 'message_id': new_id, 'disable_notification': 'true'}, timeout=15)
    if not r.get('ok'):
        print(f"{spy28}[!] could not pin the backup: {r.get('description')} (give the bot the 'Pin messages' right){reset}")
        return
    for mid in old:
        _call('unpinChatMessage', {'chat_id': LOG_CHANNEL, 'message_id': mid}, timeout=15)
    setting_set('pinned_backup_id', new_id)

def _log_worker():
    while True:
        item = _LOGQ.get()
        for _try in range(3):
            try:
                if item[0] == 'm':
                    r = _call('sendMessage', {'chat_id': LOG_CHANNEL, 'text': item[1], 'parse_mode': 'HTML',
                                              'link_preview_options': json.dumps({'is_disabled': True})})
                elif item[0] == 'p':
                    r = _call('sendPhoto', {'chat_id': LOG_CHANNEL, 'photo': item[1], 'caption': item[2], 'parse_mode': 'HTML'})
                else:
                    r = send_document(LOG_CHANNEL, item[1], item[2], item[3])
                if r.get('ok'):
                    if item[0] == 'd' and len(item) > 4 and item[4]:        # a backup: make it the pinned one
                        _pin_backup((r.get('result') or {}).get('message_id'))
                    break
                ra = (r.get('parameters') or {}).get('retry_after')
                if ra: time.sleep(min(int(ra), 30)); continue
                if r.get('description'): print(f"{spy28}[!] log channel: {r.get('description')}{reset}")
                break
            except Exception:
                break
        time.sleep(1.2)       # channels allow ~20 msgs / minute

def backup_now(reason='backup', chat_id=None):
    """Consistent copy of the database -> log channel (and optionally to an admin chat)."""
    try:
        tmp = DB_PATH + '.bak'
        s = sqlite3.connect(DB_PATH); d = sqlite3.connect(tmp); s.backup(d); d.close(); s.close()
        with open(tmp, 'rb') as f: data = f.read()
        os.remove(tmp)
        stamp = _dt.datetime.now(_IST).strftime('%Y%m%d_%H%M')
        name = f'checker_backup_{stamp}.sqlite3'
        with db() as con: users_n = con.execute("SELECT COUNT(*) n FROM users").fetchone()['n']
        pin = users_n > 0 and not _RESTORE['failed']      # never pin an empty database / one that could not be restored
        cap = (f"💾 <b>{sc('Database backup')}</b> ‣ {esc(reason)}\n"
               f"{P('calendar')} {_fmt(_now())}\n{P('box')} {len(data) // 1024} KB · {P('group')} {users_n}"
               + ("" if pin else f"\n⚠️ {sc('Not pinned: the database is empty or the start-up restore failed.')}"))
        log_doc(name, data, cap, pin=pin)
        if chat_id: send_document(chat_id, name, data, cap)
        return True
    except Exception as e:
        print(f"{spy28}[!] backup failed: {e}{reset}")
        return False

def _backup_worker():
    time.sleep(60)
    while True:
        backup_now('auto · every 30 min')
        time.sleep(BACKUP_EVERY)

def _download_file(file_id):
    r = _call('getFile', {'file_id': file_id})
    path = (r.get('result') or {}).get('file_path')
    if not path: return None
    try:
        resp = requests.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{path}", timeout=90)
        return resp.content if resp.ok else None
    except Exception:
        return None

def restore_from_bytes(data):
    """Validate an uploaded backup and load it into the live database. -> (ok, message)"""
    tmp = DB_PATH + '.restore'
    try:
        with open(tmp, 'wb') as f: f.write(data)
        src = sqlite3.connect(tmp)
        try:
            if src.execute("PRAGMA integrity_check").fetchone()[0] != 'ok':
                return False, 'The file is corrupted.'
            names = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {'users', 'premium', 'usage_daily', 'payments'} <= names:
                return False, 'This is not a backup file of this bot.'
            cur = sqlite3.connect(DB_PATH); sf = sqlite3.connect(DB_PATH + '.before_restore')
            cur.backup(sf); sf.close(); cur.close()          # safety copy of the current data first
            dst = sqlite3.connect(DB_PATH, timeout=30)
            try: src.backup(dst)
            finally: dst.close()
        finally:
            src.close()
        init_db()          # adds any table an older backup does not have
        _RESTORE['failed'] = False
        return True, ''
    except Exception as e:
        return False, str(e)
    finally:
        try: os.remove(tmp)
        except Exception: pass

def _local_freshness():
    """Newest activity stored in the local database (0 = empty / brand new)."""
    with db() as con:
        return max((con.execute(q).fetchone()[0] or 0) for q in (
            "SELECT MAX(last_seen) FROM users", "SELECT MAX(ts) FROM check_log", "SELECT MAX(created_at) FROM payments"))

def restore_from_pinned():
    """At start-up: load the newest backup = the file pinned in the log channel. It never replaces local data
    that is newer than the backup (so a VPS with a persistent disk keeps its fresher database). -> status text"""
    if not LOG_CHANNEL or os.getenv('AUTO_RESTORE', '1') != '1': return 'off'
    def fail(why):
        _RESTORE['failed'] = True
        print(f"{spy28}[!] auto-restore: {why}{reset}")
        if OWNER_ID: send_message(OWNER_ID, f"{E('warn')} <b>{sc('Auto-restore failed')}</b>\n{esc(why)}\n"
                                            f"{sc('New backups will not be pinned until a restore works. Use /restore to load a file by hand.')}")
        return 'failed'
    r = {}
    for _t in range(3):
        r = _call('getChat', {'chat_id': LOG_CHANNEL}, timeout=15)
        if r.get('ok'): break
        time.sleep(2)
    if not r.get('ok'): return fail(f"could not read the log channel ({r.get('description', 'no answer')}). Is the bot an admin there?")
    pm = (r.get('result') or {}).get('pinned_message')
    if not pm: print(f"{spy28}auto-restore: nothing is pinned in the log channel yet{reset}"); return 'nothing pinned'
    doc = pm.get('document') or {}
    if not str(doc.get('file_name', '')).lower().endswith('.sqlite3'):
        return fail("the pinned message in the log channel is not a .sqlite3 backup file.")
    if _local_freshness() >= int(pm.get('date') or 0) > 0:
        setting_set('pinned_backup_id', pm['message_id'])
        print(f"{spy28}auto-restore: local data is newer than the pinned backup, keeping it{reset}"); return 'local newer'
    data = None
    for _t in range(3):
        data = _download_file(doc['file_id'])
        if data: break
        time.sleep(2)
    if not data: return fail("could not download the pinned backup file.")
    ok, err = restore_from_bytes(data)
    if not ok: return fail(f"the pinned backup could not be loaded: {err}")
    setting_set('pinned_backup_id', pm['message_id'])
    with db() as con: n = con.execute("SELECT COUNT(*) n FROM users").fetchone()['n']
    print(f"{spy28}auto-restore: loaded {doc.get('file_name')} ({n} users){reset}")
    if OWNER_ID: send_message(OWNER_ID, "\n".join([bq(f"{E('ok')} {sc('Backup restored on start')}"), "",
        row('box', 'File', esc(doc.get('file_name', ''))), row('calendar', 'Made', _fmt(pm.get('date'))), row('group', 'Users', n)]))
    return 'restored'

# ─────────────────────────── check log + admin report ──────────────────────
def log_check(uid, email, result, src='bot'):
    try:
        with db() as con:
            con.execute("INSERT INTO check_log(user_id,email,result,ts,src) VALUES(?,?,?,?,?)", (uid, email, result, _now(), src))
    except Exception as e:
        print(f"{spy28}[!] check log: {e}{reset}")

def _check_counts(since=None, src='bot'):
    with db() as con:
        if since is None:
            rs = con.execute("SELECT result, COUNT(*) n FROM check_log WHERE src=? GROUP BY result", (src,)).fetchall()
        else:
            rs = con.execute("SELECT result, COUNT(*) n FROM check_log WHERE src=? AND ts>=? GROUP BY result", (src, since)).fetchall()
    d = {r['result']: r['n'] for r in rs}
    t, f, u = d.get('taken', 0), d.get('not_taken', 0), d.get('unknown', 0)
    return t + f + u, t, f, u

def check_report_text():
    now = _now(); day0 = now - (now + 19800) % 86400
    lines = [bq(f"{E('stats')} {sc('Check report')}"), ""]
    for name, since in (('Last 1 hour', now - 3600), ('Today', day0), ('All time', None)):
        tot, t, f, u = _check_counts(since)
        lines += [f"{E('calendar')} <b>{sc(name)}</b>",
                  row('mail', 'Checks Done', tot),
                  f"{E('err')} {sc('Taken')} ➛ <b>{t}</b>  ·  {E('ok')} {sc('Free')} ➛ <b>{f}</b>  ·  ❔ {sc('Unknown')} ➛ <b>{u}</b>",
                  ""]
    lines += [SEP, f"{E('link')} <b>{sc('API checks (counted separately)')}</b>"]
    for name, since in (('Last 1 hour', now - 3600), ('Today', day0), ('All time', None)):
        tot, t, f, u = _check_counts(since, 'api')
        lines.append(f"{sc(name)} ➛ <b>{tot}</b> · {sc('taken')} {t} · {sc('free')} {f} · {sc('unknown')} {u}")
    with db() as con:
        rs = con.execute("SELECT email, MAX(ts) AS lt FROM check_log WHERE result='not_taken' AND ts>=? "
                         "GROUP BY email ORDER BY lt DESC LIMIT 10", (now - 3600,)).fetchall()
    lines += [SEP, f"{E('ok')} <b>{sc('Latest free mails (last 1 hour)')}</b>"]
    if rs:
        for i, r in enumerate(rs, 1):
            tm = _dt.datetime.fromtimestamp(r['lt'], _IST).strftime('%I:%M %p')
            lines.append(f"{i}. <code>{esc(r['email'])}</code> · {tm}")
    else:
        lines.append(sc('None found in the last hour.'))
    lines += ["", f"{E('time')} {sc('Updated')} {_fmt(now)}"]
    return "\n".join(lines)

def smtp_report():
    """Admin /smtp: is the checker back-end reachable from this host?"""
    lines = [bq(f"{E('stats')} {sc('Checker status')} ({esc(engine.MODE_NAME)})"), ""]
    for ok, label, detail in engine.diagnose():
        lines.append(f"{E('ok') if ok else E('err')} <code>{esc(label)}</code> ➛ {esc(detail)}")
    lines += [SEP, row('bolt', 'Rate', f"{engine.SMTP_RATE:g}/s"),
              row('ok', 'Answered', engine.STATS['ok']), row('warn', 'Unknown', engine.STATS['fail'])]
    if engine.STATS['last_err']:
        lines.append(row('err', 'Last Error', f"<code>{esc(engine.STATS['last_err'])}</code>"))
    return "\n".join(lines)

# ─────────────────────────── users: register / export ──────────────────────
def register(frm, ref=None):
    uid = frm.get('id')
    if not uid: return
    name = ((frm.get('first_name') or '') + ' ' + (frm.get('last_name') or '')).strip()
    un = frm.get('username') or ''
    new = False; total = 0
    with db() as con:
        r = con.execute("SELECT username, name, last_seen FROM users WHERE user_id=?", (uid,)).fetchone()
        if r:        # write only when something changed or the last write is over a minute old (saves a disk sync per tap)
            if r['username'] != un or r['name'] != name or _now() - int(r['last_seen'] or 0) > 60:
                con.execute("UPDATE users SET username=?, name=?, last_seen=? WHERE user_id=?", (un, name, _now(), uid))
        else:
            # remember who referred this brand-new user; the referrer is paid later, by credit_referral(),
            # once the new user has joined every required chat
            rb = ref if (ref and ref != uid and con.execute("SELECT 1 FROM users WHERE user_id=?", (ref,)).fetchone()) else None
            con.execute("INSERT INTO users(user_id,username,name,joined_at,last_seen,referred_by) VALUES(?,?,?,?,?,?)",
                        (uid, un, name, _now(), _now(), rb)); new = True
            total = con.execute("SELECT COUNT(*) n FROM users").fetchone()['n']
    if new:
        log(f"{P('title')} <b>{sc('New user')}</b> #{total}\n{_utag(uid, name, un)}\n"
            f"{P('calendar')} {_fmt(_now())}")

def users_csv():
    out = ["id,username,name,plan,plan_expires,used_today,total_checks,joined,last_seen,banned"]
    with db() as con: rs = con.execute("SELECT * FROM users ORDER BY joined_at").fetchall()
    for r in rs:
        key, exp = plan_info(r['user_id'])
        nm = (r['name'] or '').replace('"', "'")
        out.append(f"{r['user_id']},{r['username'] or ''},\"{nm}\",{PLANS[key]['name'] if key else 'Free'},"
                   f"{_fmt(exp) if key else ''},{used_today(r['user_id'])},{total_checks(r['user_id'])},"
                   f"{_fmt(r['joined_at'])},{_fmt(r['last_seen'])},{r['banned']}")
    return "\n".join(out), len(rs)

def export_users(chat_id):
    csv_, n = users_csv()
    cap = f"{P('group')} <b>{sc('All users')}</b> ‣ {n}"
    send_document(chat_id, 'users.csv', csv_, cap)
    log_doc('users.csv', csv_, cap)

# ─────────────────────────── screens ───────────────────────────────────────
def _lim_txt(uid):
    lim = user_limit(uid); b = bonus_of(uid)
    base = f"{min(used_today(uid), lim) if lim is not None else used_today(uid)} / {'∞' if lim is None else lim}"
    return base + (f"  (+{b} {sc('bonus')})" if b and lim is not None else '')

def home_text(uid, name):
    key, exp = plan_info(uid)
    if is_admin(uid): plan = sc('Admin')
    elif key:         plan = f"{sc(PLANS[key]['name'])} ({_dshort(exp)})"
    else:             plan = sc('Free')
    return "\n".join([
        bq(f"{E('user')} {sc('Welcome')}, {esc(name or 'friend')}"),
        head('title', BOT_TITLE, ' ❗️'),
        "",
        row('star', 'Plan', plan),
        row('mail', 'Today', _lim_txt(uid)),
        row('box', 'Bulk Limit', f"{BULK_MAX} / {sc('batch')}"),
        SEP,
        f"{E('bolt')} {sc('Pick a mode to start checking')}",
    ] + _credit())

def home_kb(uid):
    rows = [
        [btn('Single Mode', 'mail', callback_data='mode_single'), btn('Bulk Mode', 'box', callback_data='mode_bulk')],
        [btn('My Premium', 'star', callback_data='mypremium'), btn('My Statistics', 'stats', callback_data='mystats')],
        [btn('Buy Premium', 'pay', style='primary', callback_data='buy'), btn('API Access', 'link', callback_data='api')],
        [btn('Redeem', 'bolt', callback_data='redeem'), btn('Free Checks', 'party', callback_data='free')],
    ]
    if CHANNEL_URL: rows.append([btn('Updates', 'channel', url=CHANNEL_URL)])
    if is_admin(uid): rows.append([btn('Admin Panel', 'admin', callback_data='admin')])
    return kb(*rows)

def back_kb(*top):
    return kb(*top, [btn('Main Menu', 'home', callback_data='back_menu')])

def send_welcome(chat_id):
    r = get_user(chat_id)
    text = home_text(chat_id, (r['name'] if r else '') or '')
    markup = home_kb(chat_id)
    cbm = _CB.pop(chat_id, None)
    if cbm:
        mid, is_photo = cbm
        if not is_photo:
            res = _edit_raw(chat_id, mid, text, markup)
            if res.get('ok') or 'not modified' in _desc(res):
                _PANEL[chat_id] = mid; return
        _del(chat_id, mid)
    show_panel(chat_id, text, markup)

def send_single_prompt(chat_id, message_id=None):
    text = "\n".join([
        bq(f"{E('mail')} {sc('Single mode')}"), "",
        row('pin', 'Input', sc('Send a username or email address')),
        row('pin', 'Example', "<code>john</code>  <code>john@hi2.in</code>"),
        row('mail', 'Today', _lim_txt(chat_id)),
        SEP,
        f"{E('bolt')} {sc('Your request is processed after you submit your input.')}",
    ] + _credit())
    markup = back_kb()
    if message_id: _edit_raw(chat_id, message_id, text, markup)
    else: send_message(chat_id, text, reply_markup=markup)

def send_bulk_prompt(chat_id, message_id=None):
    text = "\n".join([
        bq(f"{E('box')} {sc('Bulk mode')}"), "",
        row('pin', 'Format', "<code>name@hi2.in</code>  <code>name@telegmail.com</code>"),
        row('pin', 'Separate By', sc('Space, comma or new line')),
        row('pin', 'Example', "<code>john@hi2.in, jane@telegmail.com</code>"),
        row('box', 'Max Per Batch', BULK_MAX),
        row('time', 'Cooldown', f"{CHUNK_COOLDOWN}s / {CHUNK_SIZE} {sc('mails')}"),
        row('mail', 'Today', _lim_txt(chat_id)),
        SEP,
        f"{E('bolt')} {sc('Your request is processed after you submit your input.')}",
        f"{E('pin')} {sc('Use /start to return to the main menu.')}",
    ] + _credit())
    markup = back_kb()
    if message_id: _edit_raw(chat_id, message_id, text, markup)
    else: send_message(chat_id, text, reply_markup=markup)

def limit_text(uid):
    return "\n".join([
        bq(f"{E('ban')} {sc('Daily limit reached')}"), "",
        row('mail', 'Used Today', _lim_txt(uid)),
        row('time', 'Resets', f"{sc('Midnight')} IST"),
        SEP,
        f"{E('star')} {sc('Go premium or earn free checks to keep checking today.')}",
    ])

def send_limit(chat_id):
    send_message(chat_id, limit_text(chat_id),
                 reply_markup=back_kb([btn('Buy Premium', 'pay', style='primary', callback_data='buy')],
                                      [btn('Free Checks', 'party', callback_data='free')]))

def plans_text():
    lines = [bq(f"{E('pay')} {sc('Premium plans')}"), "",
             row('user', 'Free', f"{FREE_DAILY} / {sc('day')}")]
    for k, p in PLANS.items():
        lim = sc('Unlimited') if p['limit'] is None else f"{p['limit']} / {sc('day')}"
        lines.append(row('star', p['name'], f"₹{p['price']} · {lim} · {p['days']} {sc('days')}"))
    lines += [SEP, f"{E('pay')} {sc('Select a plan to get your payment QR.')}"]
    return "\n".join(lines)

def plans_kb():
    rows = [[btn(f"{p['name']} — ₹{p['price']}", 'star', callback_data=f"plan:{k}")] for k, p in PLANS.items()]
    rows.append([btn('Free Checks', 'party', callback_data='free')])
    rows.append([btn('Main Menu', 'home', callback_data='back_menu')])
    return kb(*rows)

def upi_link(price, note):
    return f"upi://pay?pa={UPI_ID}&pn={_quote(UPI_NAME)}&am={price}&cu=INR&tn={_quote(note)}"

def make_qr(data):
    if qrcode is None: return None
    try:
        q = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
        q.add_data(data); q.make(fit=True)
        buf = BytesIO(); q.make_image(fill_color="black", back_color="white").save(buf)
        return buf.getvalue()
    except Exception:
        return None

def _my_premium_text(uid):
    key, exp = plan_info(uid)
    if key:
        lim = PLANS[key]['limit']
        return "\n".join([
            bq(f"{E('star')} {sc('Premium member')}"), "",
            row('star', 'Plan', sc(PLANS[key]['name'])),
            row('calendar', 'Active Until', _fmt(exp)),
            row('bolt', 'Daily Limit', sc('Unlimited') if lim is None else lim),
            row('mail', 'Used Today', _lim_txt(uid)),
        ]), True
    return "\n".join([
        bq(f"{E('user')} {sc('You are on the free plan')}"), "",
        row('bolt', 'Daily Limit', user_limit(uid)),
        row('mail', 'Used Today', _lim_txt(uid)),
        SEP, f"{E('star')} {sc('Go premium for 100, 200 or unlimited checks a day.')}",
    ]), False

# ─────────────────────────── checking UI ───────────────────────────────────
_STATUS = {'taken': ('err', 'Tᴀᴋᴇɴ'), 'not_taken': ('ok', 'Nᴏᴛ Tᴀᴋᴇɴ')}

def animate_check(chat_id, email, stop_event, frames_per_sec=0.5):
    """live spinner message; returned function turns it into the final report"""
    holder = {'id': None}
    def loop():
        i = 0
        while not stop_event.is_set():
            f = SPINNER[i % len(SPINNER)]
            t = f"{E('spin')} <b>{sc('Checking')}</b> ➛ <code>{esc(email)}</code> {f}"
            if holder['id'] is None: holder['id'] = send_message(chat_id, t)
            else: edit_message(chat_id, holder['id'], t)
            i += 1
            stop_event.wait(1 / frames_per_sec)
    th = threading.Thread(target=loop, daemon=True); th.start()
    def finish(result_text, reply_markup=None):
        stop_event.set(); th.join(timeout=3)
        if holder['id'] is None: send_message(chat_id, result_text, reply_markup=reply_markup)
        else: _edit_raw(chat_id, holder['id'], result_text, reply_markup)
    return finish

_BUSY, _bl = set(), threading.Lock()
def _acquire(uid):
    with _bl:
        if uid in _BUSY: return False
        _BUSY.add(uid); return True
def _release(uid):
    with _bl: _BUSY.discard(uid)

def _result_kb():
    return back_kb(*([[btn('Channel', 'channel', url=CHANNEL_URL)]] if CHANNEL_URL else []))

def _single_job(chat, email):
    try:
        stop = threading.Event(); fin = animate_check(chat, email, stop)
        res = check_hi2_email(email); stop.set()
        log_check(chat, email, res)
        if res != 'unknown': add_usage(chat, 1)
        if res in _STATUS: e, label = _STATUS[res]; status = f"{E(e)} <b>{label}</b>"
        else: status = "💭 <b>Uɴᴋɴᴏᴡɴ</b>"
        rem = remaining(chat)
        text = "\n".join([
            bq(f"{E('stats')} {sc('Availability report')} 💐"), "",
            row('mail', 'Email', f"<code>{esc(email)}</code>"),
            row('star', 'Status', status),
            row('bolt', 'Left Today', '∞' if rem is None else rem),
        ])
        fin(text, _result_kb())
        log(f"{P('mail')} <b>{sc('Single check')}</b>\n{_utag_id(chat)}\n"
            f"{P('mail')} <code>{esc(email)}</code> ➛ <b>{res}</b>")
    except Exception as ex:
        print(f"{spy28}[!] single job: {ex}{reset}")
    finally:
        _release(chat)

_LOCAL_RE = _re.compile(r'[a-z0-9][a-z0-9._%+-]{0,63}')

def process_single(chat_id, raw_input):
    tidy_last(chat_id)
    A = (raw_input or '').strip().lower()
    if not A: return
    if '@' in A:
        h, d = A.split('@', 1)
        if d not in SUPPORTED_DOMAINS:
            send_message(chat_id, "\n".join([
                bq(f"{E('err')} {sc('Invalid domain')}"), "",
                sc('Please use one of the supported domains'),
                "<code>" + ", ".join('@' + x for x in SUPPORTED_DOMAINS) + "</code>"]),
                reply_markup=back_kb())
            return
    else:
        h, d = A, SUPPORTED_DOMAINS[0]
    if not _LOCAL_RE.fullmatch(h):               # also blocks spaces / newlines (keeps SMTP commands clean)
        return notice(chat_id, "\n".join([
            bq(f"{E('err')} {sc('Invalid username')}"), "",
            sc('Use letters, numbers and . _ % + - only (max 64).')]), ttl=10, reply_markup=back_kb())
    email = f"{h}@{d}"
    rem = remaining(chat_id)
    if rem is not None and rem < 1: return send_limit(chat_id)
    if not _acquire(chat_id):
        return notice(chat_id, f"{E('warn')} {sc('Your previous check is still running, please wait.')}", ttl=6)
    threading.Thread(target=_single_job, args=(chat_id, email), daemon=True).start()

def _cooldown_secs(done, total, unlimited):
    """Cooldown to apply after `done` mails of `total` (0 = none).
    Free/premium: CHUNK_COOLDOWN after every CHUNK_SIZE, LONG_COOLDOWN after every LONG_COOLDOWN_EVERY.
    Unlimited: UNL_COOLDOWN after every UNL_COOLDOWN_EVERY."""
    if done >= total: return 0
    if unlimited:
        return UNL_COOLDOWN if done % UNL_COOLDOWN_EVERY == 0 else 0
    if done % LONG_COOLDOWN_EVERY == 0: return LONG_COOLDOWN
    if done % CHUNK_SIZE == 0: return CHUNK_COOLDOWN
    return 0

def _bulk_job(chat, items):
    pool = None
    try:
        n = len(items); unlimited = user_limit(chat) is None
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(max(1, BULK_WORKERS)); futs = {}
        cnt = {'t': 0, 'f': 0, 'u': 0}; all_lines = []; chunk_lines = []; mid = None
        parts = (n + CHUNK_SIZE - 1) // CHUNK_SIZE

        def render(part, extra=''):
            tail = f" · {part}/{parts}" if parts > 1 else ''
            return "\n".join([bq(f"{E('stats')} {sc('Availability report')} 💐{tail}"), ""]
                             + chunk_lines + ([extra] if extra else []))

        for i, em in enumerate(items, 1):
            part = (i - 1) // CHUNK_SIZE + 1
            cur = f"{E('spin')} <b>{sc('Checking')}</b> ➛ <code>{esc(em)}</code> ({i}/{n})"
            if (i - 1) % CHUNK_SIZE == 0:                      # new chunk -> check its mails in parallel
                for j in range(i, min(i + CHUNK_SIZE, n + 1)): futs[j] = pool.submit(check_hi2_email, items[j - 1])
                chunk_lines = []; mid = send_message(chat, render(part, cur))
            elif mid:
                _edit_raw(chat, mid, render(part, cur))
            try: res = futs.pop(i).result()
            except Exception: res = 'unknown'
            log_check(chat, em, res)
            if res == 'taken':       a, b_ = '❌', 'Tᴀᴋᴇɴ'; cnt['t'] += 1
            elif res == 'not_taken': a, b_ = '🍀', 'Fʀᴇᴇ';  cnt['f'] += 1
            else:                    a, b_ = '❔', 'Uɴᴋɴᴏᴡɴ'; cnt['u'] += 1
            if res != 'unknown': add_usage(chat, 1)
            line = f"{i}. {a} <code>{esc(em)}</code> ➛ <b>{b_}</b>"
            chunk_lines.append(line); all_lines.append(line)
            time.sleep(0.2)
            wait = _cooldown_secs(i, n, unlimited)
            if wait and mid:                                   # cooldown with a live countdown
                end = time.time() + wait
                last_left = None
                while True:
                    left = int(end - time.time() + 0.99)
                    if left <= 0: break
                    if left != last_left:
                        last_left = left
                        done_blocks = int(10 * (wait - left) / wait)
                        bar = '█' * done_blocks + '░' * (10 - done_blocks)
                        _edit_raw(chat, mid, render(part, "\n".join([
                            SEP,
                            f"{E('time')} <b>{sc('Cooldown')}</b> ➛ <b>{left}s</b>",
                            f"<code>{bar}</code>",
                            f"{E('bolt')} {sc('Next')} {CHUNK_SIZE} {sc('mails start automatically')}"])))
                    time.sleep(0.3)
            elif wait:
                time.sleep(wait)
            if mid and (i % CHUNK_SIZE == 0 or i == n):        # chunk finished -> final text of this chunk
                _edit_raw(chat, mid, render(part))
        rem = remaining(chat)
        final = "\n".join([
            bq(f"{E('stats')} {sc('Bulk summary')} 💐"), "",
            row('ok', 'Total Checked', n),
            row('err', 'Taken', cnt['t']) + "  ·  " + row('ok', 'Free', cnt['f']),
            row('bolt', 'Left Today', '∞' if rem is None else rem),
        ] + ([row('channel', 'Channel', esc(CHANNEL_HANDLE))] if CHANNEL_HANDLE else [])
          + ([f"{E('warn')} {sc('Unknown results are not counted against your limit.')}"] if cnt['u'] else []))
        send_message(chat, final, reply_markup=_result_kb())
        body = ''
        for l in all_lines:
            if len(body) + len(l) > 3200: break
            body += l + "\n"
        log(f"{P('box')} <b>{sc('Bulk check')}</b> ‣ {n}\n{_utag_id(chat)}\n" + body)
    except Exception as ex:
        print(f"{spy28}[!] bulk job: {ex}{reset}")
    finally:
        try:
            if pool: pool.shutdown(wait=False)
        except Exception: pass
        _release(chat)

def _bulk_pattern():
    doms = '|'.join(_re.escape(d) for d in SUPPORTED_DOMAINS)
    return _re.compile(r'[a-z0-9][a-z0-9._%+-]{0,63}@(?:' + doms + r')')

def _bulk_rejected(C, bad):
    lines = [bq(f"{E('err')} {sc('Wrong format')}"), "",
             row('pin', 'Format', "<code>name@hi2.in</code>  <code>name@telegmail.com</code>"),
             row('pin', 'Separate By', sc('Space, comma or new line')),
             row('pin', 'Example', "<code>john@hi2.in, jane@telegmail.com</code>"), SEP]
    if bad:
        lines.append(f"{E('err')} <b>{sc('Not accepted')}</b>")
        lines += [f"• <code>{esc(t[:40])}</code>" for t in bad[:10]]
        if len(bad) > 10: lines.append(f"… +{len(bad) - 10}")
        lines.append(SEP)
    lines.append(f"{E('bolt')} {sc('Rewrite your list in the correct format and send it again.')}")
    notice(C, "\n".join(lines), ttl=40, reply_markup=back_kb())

def process_bulk(chat_id, text):
    C = chat_id
    tokens = [t for t in _re.split(r'[,\s]+', (text or '').strip().lower()) if t]
    pat = _bulk_pattern()
    bad = [t for t in tokens if not pat.fullmatch(t)]
    if not tokens or bad:                      # anything outside name@hi2.in / name@telegmail.com -> rewrite
        with _tl: _LAST.pop(C, None)           # keep their message so they can edit it
        return _bulk_rejected(C, bad)
    tidy_last(C)
    seen = set(); B = []
    for t in tokens:
        if t not in seen: seen.add(t); B.append(t)
    rem = remaining(C)
    if rem is not None and rem < 1: return send_limit(C)
    allowed = BULK_MAX if rem is None else min(BULK_MAX, rem)
    total = len(B)
    if total > allowed:
        why = (f"{sc('Max')} {BULK_MAX} {sc('emails per batch')}" if allowed == BULK_MAX
               else f"{sc('Only')} {rem} {sc('checks left today')}")
        send_message(C, "\n".join([
            bq(f"{E('warn')} {sc('Limit applied')}"), "",
            f"{E('pin')} {why}",
            f"{E('ok')} {sc('Checking first')} <b>{allowed}</b> {sc('of')} <b>{total}</b>"]),
            reply_markup=None if allowed == BULK_MAX else kb([btn('Buy Premium', 'pay', style='primary', callback_data='buy')]))
        B = B[:allowed]
    if not _acquire(C):
        return notice(C, f"{E('warn')} {sc('Your previous check is still running, please wait.')}", ttl=6)
    threading.Thread(target=_bulk_job, args=(C, B), daemon=True).start()

# ─────────────────────────── admin screens ─────────────────────────────────
def admin_text():
    return "\n".join([bq(f"{E('admin')} {sc('Admin panel')}"), "",
                      row('pay', 'Pending Payments', pending_payments())])

def admin_kb():
    return kb(
        [btn('Statistics', 'stats', callback_data='astats'), btn('Users', 'user', callback_data='ausers')],
        [btn('Premium Users', 'star', callback_data='apremium'), btn('Broadcast', 'channel', callback_data='abroadcast')],
        [btn('Export Users', 'group', callback_data='aexport'), btn('Ban / Unban', 'ban', style='danger', callback_data='aban')],
        [btn('User Info', 'id', callback_data='auserinfo'), btn('Message One User', 'mail', callback_data='amsg')],
        [btn('Check Report', 'stats', style='primary', callback_data='acheck')],
        [btn('Backup Now', 'box', callback_data='abackup'), btn('Restore Backup', 'lock', style='danger', callback_data='arestore')],
        [btn('Create Token', 'lock', callback_data='atoken'), btn('Tokens', 'box', callback_data='atokens')],
        [btn('Tasks', 'pin', callback_data='atasks'), btn('Group Replies', 'group', callback_data='agr')],
        [btn('Force Join Check', 'lock', callback_data='afscheck')],
        [btn('Main Menu', 'home', callback_data='back_menu')])

def _admin_stats_text():
    day0 = _now() - (_now() + 19800) % 86400
    with db() as con:
        total = con.execute("SELECT COUNT(*) n FROM users").fetchone()['n']
        active = con.execute("SELECT COUNT(*) n FROM users WHERE last_seen>=?", (_now() - 7 * 86400,)).fetchone()['n']
        prem = con.execute("SELECT COUNT(*) n FROM premium WHERE expires_at>?", (_now(),)).fetchone()['n']
        banned = con.execute("SELECT COUNT(*) n FROM users WHERE banned=1").fetchone()['n']
        joined = con.execute("SELECT COUNT(*) n FROM users WHERE joined_at>=?", (day0,)).fetchone()['n']
        checks = con.execute("SELECT COALESCE(SUM(count),0) n FROM usage_daily WHERE day=?", (_today(),)).fetchone()['n']
        rev = con.execute("SELECT COALESCE(SUM(amount),0) n FROM payments WHERE status='approved'").fetchone()['n']
        keys = con.execute("SELECT COUNT(*) n FROM api_keys WHERE active=1").fetchone()['n']
        api_today = con.execute("SELECT COALESCE(SUM(ok+unknown),0) n FROM api_usage WHERE day=?", (_today(),)).fetchone()['n']
    return "\n".join([
        bq(f"{E('stats')} {sc('Admin statistics')}"), "",
        row('group', 'Total Users', total), row('bolt', 'Active 7 Days', active),
        row('star', 'Premium Users', prem), row('ban', 'Banned Users', banned),
        row('title', 'Joined Today', joined), row('mail', 'Checks Today', checks),
        row('link', 'API Keys', keys), row('link', 'API Checks Today', api_today),
        row('money', 'Revenue', f"₹{rev}"), row('pay', 'Pending Payments', pending_payments())])

def _restore_prompt():
    return "\n".join([bq(f"{E('lock')} {sc('Restore backup')}"), "",
        f"{E('pin')} {sc('Send the backup file (checker_backup_*.sqlite3) as a document now.')}",
        f"{E('warn')} {sc('This replaces the current database. A safety copy is kept on the server.')}",
        sc('Send /cancel to stop.')])

def _admin_help_text():
    return "\n".join([bq(f"{E('id')} {sc('Admin commands')}"), "",
        "<code>/userinfo @username</code>",
        "<code>/premium @username days [p100|p200|unl]</code>",
        "<code>/removepremium @username</code>",
        "<code>/setlimit @username number|default</code>",
        "<code>/msg @username your message</code>",
        "<code>/ban @username</code>  <code>/unban @username</code>",
        "<code>/users</code>  <code>/stats</code>  <code>/admin</code>",
        "<code>/backup</code>  <code>/restore</code>",
        "<code>/token [CODE] checks max_users [days]</code>",
        "<code>/tokens</code>  <code>/deltoken CODE</code>  <code>/tasks</code>",
        "<code>/givechecks @username number</code>",
        "<code>/words</code>  <code>/addword word, word</code>  <code>/delword word</code>",
        "<code>/groupreply on|off</code>  (in a group: <code>/stopreply</code> <code>/startreply</code>)",
        "<code>/fscheck</code>  (test the force-join chats)",
        "<code>/smtp</code>"])

def _userinfo_text(r):
    uid = r['user_id']; key, exp = plan_info(uid)
    return "\n".join([
        bq(f"{E('user')} {sc('User info')}"), "",
        row('user', 'Name', esc(r['name'] or '-') + (f" (@{esc(r['username'])})" if r['username'] else '')),
        row('id', 'ID', f"<code>{uid}</code>"),
        row('star', 'Plan', sc(PLANS[key]['name']) + f" ({_dshort(exp)})" if key else sc('Free')),
        row('mail', 'Today', _lim_txt(uid)), row('box', 'Total Checks', total_checks(uid)),
        row('calendar', 'Joined', _fmt(r['joined_at'])), row('time', 'Last Seen', _fmt(r['last_seen'])),
        row('ban', 'Banned', sc('Yes') if r['banned'] else sc('No'))])

# ─────────────────────────── payments ──────────────────────────────────────
def _pay_caption(pid, verdict=''):
    with db() as con:
        p = con.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
        u = con.execute("SELECT * FROM users WHERE user_id=?", (p['user_id'],)).fetchone()
    handle = f"@{u['username']}" if u and u['username'] else 'no username'
    return "\n".join([
        bq(f"{E('pay')} {sc('New payment request')} #{pid}"), "",
        row('user', 'User', f"{esc(u['name'] if u else '')} ({esc(handle)})"),
        row('id', 'ID', f"<code>{p['user_id']}</code>"),
        row('box', 'Plan', sc(PLANS[p['plan']]['name']) + f" ({p['days']} {sc('days')})"),
        row('money', 'Amount', f"₹{p['amount']}"), SEP,
        verdict or sc('Check the screenshot, then approve or reject.')])

def _pay_submit(uid, chat, m, st):
    key = st['plan']; p = PLANS[key]; fid = m['photo'][-1]['file_id']
    with db() as con:
        pid = con.execute("INSERT INTO payments(user_id,plan,days,amount,file_id,status,created_at) VALUES(?,?,?,?,?,'pending',?)",
                          (uid, key, p['days'], p['price'], fid, _now())).lastrowid
    STATE.pop(uid, None)
    markup = kb([btn('Approve', 'ok', style='success', callback_data=f"payok:{pid}"),
                 btn('Reject', 'err', style='danger', callback_data=f"payno:{pid}")])
    fwd = send_photo(OWNER_ID, fid, _pay_caption(pid), markup) if OWNER_ID else None
    log_photo(fid, _plainify(_pay_caption(pid)))
    sweep(chat)
    if fwd: tidy(chat, m['message_id'])
    send_message(chat, "\n".join([
        bq(f"{E('ok')} {sc('Screenshot received')}"), "",
        row('pin', 'Payment', f"#{pid}"), row('time', 'Status', sc('Waiting for approval')), SEP,
        f"{E('bell')} {sc('You will get a message here as soon as it is approved.')}"]),
        reply_markup=back_kb())

def notify_premium(uid, key, expiry):
    lim = PLANS[key]['limit']
    t = "\n".join([bq(f"{E('party')} {sc('Congratulations!')}"),
                   head('star', 'Premium Activated', ' ❗️'), "",
                   row('box', 'Plan', sc(PLANS[key]['name'])),
                   row('calendar', 'Valid Till', _fmt(expiry)),
                   row('bolt', 'Daily Limit', sc('Unlimited') if lim is None else lim)])
    return bool(send_message(uid, t, reply_markup=back_kb()))

def _review(cb, approve):
    uid = cb['from']['id']
    if not is_admin(uid): return answer_callback(cb['id'], 'Not allowed.', True)
    pid = int(cb['data'].split(':')[1]); status = 'approved' if approve else 'rejected'
    with db() as con:
        done = con.execute("UPDATE payments SET status=?, reviewed_at=? WHERE id=? AND status='pending'",
                           (status, _now(), pid)).rowcount
        p = con.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
    if not done or not p: return answer_callback(cb['id'], 'Already reviewed.', True)
    target = p['user_id']
    if approve:
        exp = grant(target, p['plan']); ok = notify_premium(target, p['plan'], exp)
        verdict = f"{E('ok')} <b>{sc('Approved')}</b> — {sc('until')} {_dshort(exp)}"
        log(f"{P('ok')} <b>{sc('Payment approved')}</b> #{pid}\n{_utag_id(target)}\n"
            f"{sc(PLANS[p['plan']]['name'])} · ₹{p['amount']} · {sc('until')} {_dshort(exp)}")
        threading.Thread(target=backup_now, args=('payment',), daemon=True).start()
    else:
        lines = [bq(f"{E('err')} {sc('Payment rejected')}"), "", sc('Your payment could not be verified.')]
        if SUPPORT_HANDLE: lines.append(f"{sc('If you think this is a mistake, contact')} {esc(SUPPORT_HANDLE)}")
        ok = bool(send_message(target, "\n".join(lines), reply_markup=back_kb()))
        verdict = f"{E('err')} <b>{sc('Rejected')}</b>"
        log(f"{P('err')} <b>{sc('Payment rejected')}</b> #{pid}\n{_utag_id(target)}")
    if not ok: verdict += f"\n{E('warn')} {sc('User could not be notified.')}"
    msg = cb.get('message') or {}
    _call('editMessageCaption', {'chat_id': msg['chat']['id'], 'message_id': msg['message_id'],
          'caption': _pay_caption(pid, verdict), 'parse_mode': 'HTML',
          'reply_markup': json.dumps({'inline_keyboard': []})})
    answer_callback(cb['id'], 'Done.')

# ─────────────────────────── broadcast ─────────────────────────────────────
def _broadcast_job(admin_chat, src, status_mid):
    with db() as con: ids = [r['user_id'] for r in con.execute("SELECT user_id FROM users WHERE banned=0")]
    sent = failed = 0; n = len(ids)
    for i, u in enumerate(ids, 1):
        ok = False
        for _t in range(3):
            r = _call('copyMessage', {'chat_id': u, 'from_chat_id': src[0], 'message_id': src[1]})
            if r.get('ok'): ok = True; break
            ra = (r.get('parameters') or {}).get('retry_after')
            if ra: time.sleep(min(int(ra), 30)); continue
            break
        sent += ok; failed += (not ok)
        if i % 25 == 0 and status_mid:
            edit_message(admin_chat, status_mid, f"{E('spin')} {sc('Broadcasting')} {i}/{n}")
        time.sleep(0.05)
    with db() as con:
        con.execute("INSERT INTO broadcasts(admin_id,sent,failed,created_at) VALUES(?,?,?,?)", (OWNER_ID, sent, failed, _now()))
    rep = "\n".join([head('ok', 'Broadcast Finished', ' ❗️'), "", row('ok', 'Delivered', sent),
                     row('err', 'Failed', failed), row('group', 'Total', n)])
    if status_mid: _edit_raw(admin_chat, status_mid, rep, back_kb())
    else: send_message(admin_chat, rep, reply_markup=back_kb())
    _del(*src)
    log(f"{P('channel')} <b>{sc('Broadcast finished')}</b>\n{P('ok')} {sent} · {P('err')} {failed} · {P('group')} {n}")

# ─────────────────────────── multi-step state ──────────────────────────────
STATE = {}      # uid -> {'k': ...}   payment screenshot, broadcast, message one user, redeem, tokens, tasks ...

# ═══════════ FREE CHECKS: redeem tokens · referrals · tasks ═══════════
_BOT_USER = {}
_RFAIL = {}             # uid -> timestamps of wrong redeem codes

def bot_username():
    if not _BOT_USER.get('n'):
        r = _call('getMe'); res = r.get('result') or {}
        _BOT_USER['n'] = res.get('username') or ''; _BOT_USER['id'] = res.get('id') or 0
    return _BOT_USER['n']

def bot_id():
    bot_username(); return _BOT_USER.get('id') or 0

def _ref_link(uid):
    u = bot_username()
    return f"https://t.me/{u}?start=ref_{uid}" if u else ''

def _go_free_kb(*top):
    return kb(*top, [btn('Free Checks', 'party', callback_data='free')], [btn('Main Menu', 'home', callback_data='back_menu')])

def free_text(uid):
    r = get_user(uid)
    return "\n".join([
        bq(f"{E('party')} {sc('Free checks')}"), "",
        row('bolt', 'Bonus Balance', bonus_of(uid)),
        row('group', 'Referrals', int(r['ref_count'] or 0) if r else 0), SEP,
        f"{E('bolt')} {sc('Redeem')} ➛ {sc('use a token code')}",
        f"{E('group')} {sc('Refer')} ➛ +{REF_BONUS} {sc('checks per friend')}",
        f"{E('pin')} {sc('Tasks')} ➛ {sc('complete tasks, earn checks')}",
        "", f"{E('star')} {sc('Bonus checks are used after your daily checks.')}"])

def free_kb():
    return kb([btn('Redeem Code', 'bolt', callback_data='redeem'), btn('Refer & Earn', 'group', callback_data='refer')],
              [btn('Tasks', 'pin', callback_data='tasks')],
              [btn('Main Menu', 'home', callback_data='back_menu')])

def redeem_prompt():
    return "\n".join([bq(f"{E('bolt')} {sc('Redeem code')}"), "",
                      f"{E('pin')} {sc('Send your token code now.')}", sc('Send /cancel to stop.')])

def _redeem_locked(uid):
    now = time.time(); l = [t for t in _RFAIL.get(uid, []) if now - t < 600]; _RFAIL[uid] = l
    return len(l) >= 5

def redeem_token(uid, code):
    """-> ('ok', checks) | ('invalid'|'expired'|'used'|'exhausted', None). One transaction."""
    code = (code or '').strip().upper()
    with db() as con:
        t = con.execute("SELECT * FROM tokens WHERE code=? AND active=1", (code,)).fetchone()
        if not t: return 'invalid', None
        if t['expires_at'] and t['expires_at'] < _now(): return 'expired', None
        if con.execute("SELECT 1 FROM token_uses WHERE code=? AND user_id=?", (code, uid)).fetchone(): return 'used', None
        if con.execute("UPDATE tokens SET used=used+1 WHERE code=? AND used<max_uses", (code,)).rowcount == 0:
            return 'exhausted', None
        con.execute("INSERT INTO token_uses(code,user_id,used_at) VALUES(?,?,?)", (code, uid, _now()))
        con.execute("UPDATE users SET bonus=COALESCE(bonus,0)+? WHERE user_id=?", (t['checks'], uid))
    return 'ok', t['checks']

def create_token(a):
    """args: [CODE] checks max_uses [days]  -> (code, err)"""
    a = list(a); code = None
    if a and not a[0].isdigit():
        code = _re.sub(r'[^A-Za-z0-9_-]', '', a[0]).upper()[:24]; a = a[1:]
        if len(code) < 3: return None, 'format'
    if len(a) not in (2, 3) or not all(x.isdigit() for x in a): return None, 'format'
    checks, maxu = int(a[0]), int(a[1]); days = int(a[2]) if len(a) == 3 else 0
    if checks < 1 or maxu < 1: return None, 'format'
    if not code: code = 'ER' + _secrets.token_hex(3).upper()
    with db() as con:
        if con.execute("SELECT 1 FROM tokens WHERE code=?", (code,)).fetchone(): return None, 'exists'
        con.execute("INSERT INTO tokens(code,checks,max_uses,used,expires_at,created_at,active) VALUES(?,?,?,0,?,?,1)",
                    (code, checks, maxu, _now() + days * 86400 if days else None, _now()))
    return code, ''

def token_created_text(code):
    with db() as con: t = con.execute("SELECT * FROM tokens WHERE code=?", (code,)).fetchone()
    return "\n".join([bq(f"{E('ok')} {sc('Token created')}"), "",
        row('lock', 'Code', f"<code>{esc(code)}</code>"), row('bolt', 'Checks', t['checks']),
        row('group', 'Max Users', t['max_uses']),
        row('calendar', 'Expires', _dshort(t['expires_at']) if t['expires_at'] else sc('Never'))])

def admin_tokens_screen():
    with db() as con:
        ts = con.execute("SELECT * FROM tokens WHERE active=1 ORDER BY created_at DESC LIMIT 12").fetchall()
    lines = [bq(f"{E('lock')} {sc('Tokens')}"), ""]
    if not ts: lines.append(sc('No active tokens.'))
    for t in ts:
        exp = _dshort(t['expires_at']) if t['expires_at'] else sc('Never')
        lines.append(f"<code>{esc(t['code'])}</code> ➛ {t['checks']} {sc('checks')} · {t['used']}/{t['max_uses']} · {exp}")
    rows = [[btn(f"Delete {t['code']}", 'err', style='danger', callback_data=f"tokdel:{t['code']}")] for t in ts[:8]]
    rows += [[btn('Create Token', 'ok', style='success', callback_data='atoken')], [btn('Admin Panel', 'admin', callback_data='admin')]]
    return "\n".join(lines), kb(*rows)

def token_prompt():
    return "\n".join([bq(f"{E('lock')} {sc('Create token')}"), "",
        f"{E('pin')} {sc('Send')}: <code>checks max_users [days]</code>",
        f"{sc('Example')}: <code>50 10 7</code> ({sc('50 checks, 10 users, valid 7 days')})",
        f"{sc('Custom code')}: <code>PROMO 50 10</code>", sc('Send /cancel to stop.')])

def refer_text(uid):
    r = get_user(uid); link = _ref_link(uid)
    lines = [bq(f"{E('group')} {sc('Refer & earn')}"), "",
             row('bolt', 'Per Referral', f"+{REF_BONUS} {sc('checks')}"),
             row('group', 'Referred', int(r['ref_count'] or 0) if r else 0),
             row('star', 'Bonus Balance', bonus_of(uid)), SEP]
    if link: lines += [f"{E('link')} {sc('Your link')}", f"<code>{esc(link)}</code>", "",
                       f"{E('pin')} {sc('You get the bonus when a NEW user starts the bot with your link and joins all the required channels.')}"]
    else:    lines.append(f"{E('warn')} {sc('Link is unavailable right now, try again later.')}")
    return "\n".join(lines)

def refer_kb(uid):
    link = _ref_link(uid); rows = []
    if link:
        share = "https://t.me/share/url?url=" + _quote(link) + "&text=" + _quote("Check Hi2 mail availability free!")
        rows.append([btn('Share Link', 'channel', url=share)])
    rows.append([btn('Back', 'home', callback_data='free')])
    return kb(*rows)

# ── tasks ──
def task_status(uid, tid):
    with db() as con:
        r = con.execute("SELECT status FROM task_subs WHERE task_id=? AND user_id=? ORDER BY "
                        "CASE status WHEN 'approved' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, id DESC LIMIT 1", (tid, uid)).fetchone()
    return r['status'] if r else None

def tasks_screen(uid):
    with db() as con: ts = con.execute("SELECT * FROM tasks WHERE active=1 ORDER BY id DESC LIMIT 20").fetchall()
    lines = [bq(f"{E('pin')} {sc('Tasks')}"), "", row('bolt', 'Bonus Balance', bonus_of(uid)), SEP]
    if JOIN_TASKS: lines.append(f"{E('channel')} {sc('Join tasks are verified automatically. One reward per chat.')}")
    if ts: lines.append(f"{E('pin')} {sc('Pick a task, finish it and send a screenshot as proof.')}")
    elif not JOIN_TASKS: lines.append(sc('No tasks right now. Check back soon!'))
    rows = []
    for i, jt in enumerate(JOIN_TASKS):
        mark = '✅ ' if jt_done(uid, jt['handle']) else ''
        rows.append([btn(f"{mark}Join {jt['handle']} (+{jt['reward']})", _kind_emoji(jt['kind']), callback_data=f"jt:{i}")])
    for t in ts:
        mark = {'approved': '✅ ', 'pending': '⏳ '}.get(task_status(uid, t['id']), '')
        rows.append([btn(f"{mark}{t['title']} (+{t['reward']})", 'pin', callback_data=f"task:{t['id']}")])
    rows.append([btn('Back', 'home', callback_data='free')])
    return "\n".join(lines), kb(*rows)

def task_detail(uid, tid):
    with db() as con: t = con.execute("SELECT * FROM tasks WHERE id=? AND active=1", (tid,)).fetchone()
    if not t: return None, None
    st = task_status(uid, tid)
    stline = {'approved': f"{E('ok')} {sc('Completed')}", 'pending': f"{E('time')} {sc('Waiting for approval')}"}.get(st, '')
    text = "\n".join([bq(f"{E('pin')} {sc('Task')}"), "", row('pin', 'Title', esc(t['title'])),
                      row('bolt', 'Reward', f"+{t['reward']} {sc('checks')}"), SEP, esc(t['description'])]
                     + (["", stline] if stline else []))
    rows = []
    if st not in ('approved', 'pending'):
        rows.append([btn('Submit Proof', 'camera', style='success', callback_data=f"tsub:{tid}")])
    rows.append([btn('Back To Tasks', 'home', callback_data='tasks')])
    return text, kb(*rows)

# ── force-subscribe, referral payout, join tasks ──
_WARNED = {}      # chat -> time of the last warning sent to the owner
_FS_POOL = ThreadPoolExecutor(24)
# Membership cache. People who have NOT joined are never cached (they are re-checked live every time), and
# Telegram's chat_member events remove a user from the cache the instant they leave or get banned.
# FS_CACHE_TTL is only the safety net for an event that never arrives; set it to 0 for a live check on every tap.
FS_CACHE_TTL = _env_int('FS_CACHE_TTL', 30)
_FSC = {}         # (user id, chat) -> ('joined' | 'banned', time)

def _kind_emoji(kind): return 'channel' if kind == 'channel' else 'group'
def _join_url(handle): return "https://t.me/" + handle.lstrip('@')

def _warn_owner(handle, why):
    print(f"{spy28}[!] cannot check membership of {handle}: {why}{reset}")
    if OWNER_ID and time.time() - _WARNED.get(handle.lower(), 0) > 1800:       # at most every 30 minutes per chat
        _WARNED[handle.lower()] = time.time()
        send_message(OWNER_ID, "\n".join([bq(f"{E('warn')} {sc('Force-join problem')}"), "",
            row('channel', 'Chat', esc(handle)), row('err', 'Telegram Says', esc(why)), SEP,
            f"{E('lock')} {sc('Users are BLOCKED until this is fixed, because their membership cannot be verified.')}",
            sc('Make the bot an admin in that chat and check the username. Send /fscheck to test.')]))

def _joined_status(st, res=None):
    return st in ('creator', 'administrator', 'member') or (st == 'restricted' and bool((res or {}).get('is_member')))

def _on_chat_member(cm):
    """Telegram tells us the moment someone joins, leaves or is banned in a required chat (needs the bot to be
    admin there). Keeps the cache exact so a user who leaves is locked out on their very next tap."""
    un = ('@' + (cm.get('chat') or {}).get('username', '')).lower()
    if un not in {c['handle'].lower() for c in FORCE_SUB}: return
    new = cm.get('new_chat_member') or {}; uid = (new.get('user') or {}).get('id'); st = new.get('status')
    if not uid: return
    if _joined_status(st, new): _FSC[(uid, un)] = ('joined', time.time())
    elif st == 'kicked':        _FSC[(uid, un)] = ('banned', time.time())
    else:                       _FSC.pop((uid, un), None)          # left: the next check goes live and says 'left'

def chat_status(uid, handle, fresh=False):
    """'joined' | 'banned' | 'left', or None when Telegram cannot tell (bot is not an admin there, wrong
    username, network down). Uses the short event-synced cache unless fresh=True."""
    key = (uid, handle.lower()); hit = _FSC.get(key)
    if hit and not fresh and FS_CACHE_TTL and time.time() - hit[1] < FS_CACHE_TTL: return hit[0]
    r = {}
    for _try in range(2):                   # one retry for a network blip
        r = _call('getChatMember', {'chat_id': handle, 'user_id': uid}, timeout=10)
        if r.get('ok') or r.get('description'): break
    if not r.get('ok'):
        _FSC.pop(key, None)
        if r.get('description'): _warn_owner(handle, r['description'])
        return None
    res = r.get('result') or {}; st = res.get('status')
    out = 'joined' if _joined_status(st, res) else ('banned' if st == 'kicked' else 'left')
    if out == 'left': _FSC.pop(key, None)                    # not joined: never cached
    else:
        if len(_FSC) > 30000: _FSC.clear()
        _FSC[key] = (out, time.time())
    return out

def is_member(uid, handle, fresh=False):
    """True / False, or None when Telegram cannot tell."""
    st = chat_status(uid, handle, fresh)
    return None if st is None else (st == 'joined')

def _ban_text(uid, handle, verdict=''):
    return "\n".join([bq(f"{E('ban')} {sc('Banned from a required chat')}"), "",
        row('user', 'User', _utag_id(uid)), row('channel', 'Chat', esc(handle)), SEP,
        f"{E('ok')} {sc('The user can still use the bot. Unban lets them join; Ignore just closes this.')}"]
        + (["", verdict] if verdict else []))

def _ban_notice(uid, handle, idx):
    """Tell the admins once that a user is banned from a required chat. Their access is never affected."""
    with db() as con:
        r = con.execute("SELECT status FROM ban_notices WHERE user_id=? AND chat=?", (uid, handle.lower())).fetchone()
        if r and r['status'] in ('pending', 'ignored'): return
        con.execute("INSERT OR REPLACE INTO ban_notices(user_id,chat,status,ts) VALUES(?,?, 'pending', ?)",
                    (uid, handle.lower(), _now()))
    markup = kb([btn('Unban', 'ok', style='success', callback_data=f"bnu:{uid}:{idx}"),
                 btn('Ignore', 'err', callback_data=f"bni:{uid}:{idx}")])
    for a in sorted({x for x in [OWNER_ID, *ADMIN_IDS] if x}):
        send_message(a, _ban_text(uid, handle), reply_markup=markup)

def _ban_review(cb, unban):
    if not is_admin(cb['from']['id']): return answer_callback(cb['id'], 'Not allowed.', True)
    try: _x, uid_s, idx_s = cb['data'].split(':'); uid = int(uid_s); idx = int(idx_s); handle = FORCE_SUB[idx]['handle']
    except Exception: return answer_callback(cb['id'])
    with db() as con:
        r = con.execute("SELECT status FROM ban_notices WHERE user_id=? AND chat=?", (uid, handle.lower())).fetchone()
    if not r or r['status'] != 'pending': return answer_callback(cb['id'], 'Already handled.', True)
    if unban:
        res = _call('unbanChatMember', {'chat_id': handle, 'user_id': uid, 'only_if_is_banned': 'true'}, timeout=15)
        if not res.get('ok'):
            return answer_callback(cb['id'], ('Telegram refused: ' + str(res.get('description', 'no answer')))[:180], True)
        _FSC.pop((uid, handle.lower()), None)          # drop the cached 'banned' so the next tap re-checks live
        status, verdict = 'unbanned', f"{E('ok')} <b>{sc('Unbanned')}</b>"
    else:
        status, verdict = 'ignored', f"{E('err')} <b>{sc('Ignored')}</b>"
    with db() as con:
        con.execute("UPDATE ban_notices SET status=?, ts=? WHERE user_id=? AND chat=?", (status, _now(), uid, handle.lower()))
    answer_callback(cb['id'], 'Done.')
    msg = cb.get('message') or {}
    if msg.get('chat'): _edit_raw(msg['chat']['id'], msg['message_id'], _ban_text(uid, handle, verdict), kb())
    log(f"{P('ban')} <b>{sc('Ban notice')}</b> {esc(handle)} ➛ {status}\n{_utag_id(uid)}")

def fs_state(uid, fresh=False):
    """Live check of every required chat (in parallel). -> (missing, banned, unverified)
      missing    = chats the user has not joined.
      banned     = chats the user is banned from. They cannot join those, so a banned user is let through
                   completely (the other chats are not demanded) and the admins are told.
      unverified = chats Telegram would not answer for (bot not admin there, wrong username, network).
                   These BLOCK the user as well: nobody gets in without being verified.
    Admins skip the check. Nothing is cached, so someone who leaves is locked out on their very next tap."""
    if is_admin(uid): return [], [], []
    sts = list(_FS_POOL.map(lambda c: chat_status(uid, c['handle'], fresh), FORCE_SUB))
    miss = [c for c, s in zip(FORCE_SUB, sts) if s == 'left']
    unk = [c for c, s in zip(FORCE_SUB, sts) if s is None]
    banned = [c for c, s in zip(FORCE_SUB, sts) if s == 'banned']
    if banned:
        for i, (c, s) in enumerate(zip(FORCE_SUB, sts)):
            if s == 'banned':
                try: _ban_notice(uid, c['handle'], i)
                except Exception as e: print(f"{spy28}[!] ban notice: {e}{reset}")
        return [], banned, []
    return miss, [], unk

def fs_missing(uid, fresh=False):
    """Everything that blocks the user right now (not joined + could not verify)."""
    miss, _b, unk = fs_state(uid, fresh)
    return miss + unk

def fs_text(miss, unk=()):
    left = {c['handle'] for c in miss}; cant = {c['handle'] for c in unk}
    lines = [bq(f"{E('lock')} {sc('Join to continue')}"), "",
             f"{E('pin')} {sc('You must join every chat below to use the bot, then tap Verify.')}", SEP]
    for c in FORCE_SUB:
        mark = E('err') if c['handle'] in left else (E('warn') if c['handle'] in cant else E('ok'))
        lines.append(f"{mark} {esc(c['handle'])} · {sc(c['kind'])}")
    if cant:
        lines += [SEP, f"{E('warn')} {sc('Could not verify some chats right now. Tap Verify to try again in a moment.')}"]
    lines += [SEP, f"{E('group')} {sc('Referral rewards also need all of these.')}"]
    return "\n".join(lines)

def fs_kb(miss, unk=()):
    rows = [[btn(f"Join {c['handle']}", _kind_emoji(c['kind']), url=_join_url(c['handle']))] for c in [*miss, *unk]]
    rows.append([btn("I've Joined, Verify", 'ok', style='success', callback_data='fs_check')])
    return kb(*rows)

def fs_diag():
    """Admin /fscheck: can the bot really see who is in each required chat?"""
    me = bot_id(); lines = [bq(f"{E('lock')} {sc('Force join check')}"), ""]; bad = 0
    for c in FORCE_SUB:
        h = c['handle']
        info = _call('getChat', {'chat_id': h}, timeout=10)
        if not info.get('ok'):
            bad += 1; lines.append(f"{E('err')} <b>{esc(h)}</b> ➛ {esc(info.get('description', 'no answer'))}"); continue
        mem = _call('getChatMember', {'chat_id': h, 'user_id': me}, timeout=10).get('result') or {}
        st = mem.get('status', 'not in chat')
        test = _call('getChatMember', {'chat_id': h, 'user_id': OWNER_ID or me}, timeout=10)
        can = test.get('ok')
        if st not in ('administrator', 'creator') or not can: bad += 1
        lines.append(f"{E('ok') if (st in ('administrator', 'creator') and can) else E('err')} <b>{esc(h)}</b> · {esc((info['result'].get('type') or ''))}")
        lines.append(f"   {sc('Bot')} ➛ {esc(st)} · {sc('can see members')} ➛ {'✅' if can else '❌ ' + esc(test.get('description', ''))}"
                     f" · {sc('can unban')} ➛ {'✅' if mem.get('can_restrict_members') or st == 'creator' else '⚠️'}")
    lines += [SEP, f"{E('ok')} {sc('Everything is set.')}" if not bad else
              f"{E('warn')} {sc('Fix the red items: make the bot an admin in those chats. Until then their members are blocked.')}"]
    return "\n".join(lines)

def credit_referral(uid):
    """Pay the referrer ONCE, and only after the new user started the bot AND joined every required chat."""
    with db() as con:
        r = con.execute("SELECT referred_by, ref_paid, name FROM users WHERE user_id=?", (uid,)).fetchone()
        if not r or not r['referred_by'] or r['ref_paid']: return
        if not con.execute("UPDATE users SET ref_paid=1 WHERE user_id=? AND COALESCE(ref_paid,0)=0", (uid,)).rowcount: return
        rb = r['referred_by']
        con.execute("UPDATE users SET bonus=COALESCE(bonus,0)+?, ref_count=COALESCE(ref_count,0)+1 WHERE user_id=?", (REF_BONUS, rb))
    send_message(rb, "\n".join([
        bq(f"{E('party')} {sc('New referral!')}"), "",
        row('user', 'Joined', esc(r['name'] or 'User')),
        row('bolt', 'You Got', f"+{REF_BONUS} {sc('bonus checks')}"),
        row('star', 'Bonus Balance', bonus_of(rb))]),
        reply_markup=kb([btn('Free Checks', 'party', callback_data='free')]))
    log(f"{P('group')} <b>{sc('Referral paid')}</b>\n{_utag_id(rb)} ➛ +{REF_BONUS}\n{sc('Referred')}: {_utag_id(uid)}")

def fs_guard_message(uid, chat, mid):
    """True = may continue. False = the join screen was shown (their message is removed)."""
    miss, banned, unk = fs_state(uid)
    if miss or unk:
        tidy(chat, mid); sweep(chat)
        show_panel(chat, fs_text(miss, unk), fs_kb(miss, unk)); return False
    if not banned: credit_referral(uid)       # a banned user has not really joined, so no referral reward
    return True

def jt_done(uid, handle):
    with db() as con:
        return bool(con.execute("SELECT 1 FROM join_claims WHERE user_id=? AND chat=?", (uid, handle.lower())).fetchone())

def jt_detail(uid, i):
    if not (0 <= i < len(JOIN_TASKS)): return None, None
    jt = JOIN_TASKS[i]; done = jt_done(uid, jt['handle'])
    text = "\n".join([bq(f"{E(_kind_emoji(jt['kind']))} {sc('Join task')}"), "",
        row('link', 'Chat', f"{esc(jt['handle'])} · {sc(jt['kind'])}"),
        row('bolt', 'Reward', f"+{jt['reward']} {sc('checks')}"), SEP,
        f"{E('pin')} {sc('Join, then tap Verify. The reward is given once.')}"]
        + (["", f"{E('ok')} {sc('Completed')}"] if done else []))
    rows = []
    if not done:
        rows.append([btn('Join', _kind_emoji(jt['kind']), url=_join_url(jt['handle']))])
        rows.append([btn('Verify', 'ok', style='success', callback_data=f"jv:{i}")])
    rows.append([btn('Back To Tasks', 'home', callback_data='tasks')])
    return text, kb(*rows)

def _claim_join(cb, i):
    uid = cb['from']['id']
    if not (0 <= i < len(JOIN_TASKS)): return answer_callback(cb['id'])
    jt = JOIN_TASKS[i]
    if jt_done(uid, jt['handle']): return answer_callback(cb['id'], 'You already claimed this reward.', True)
    res = is_member(uid, jt['handle'], fresh=True)
    if res is None: return answer_callback(cb['id'], 'Cannot verify right now. Please try again later.', True)
    if res is False: return answer_callback(cb['id'], 'You have not joined yet. Join first, then tap Verify.', True)
    with db() as con:
        got = con.execute("INSERT OR IGNORE INTO join_claims(user_id,chat,reward,ts) VALUES(?,?,?,?)",
                          (uid, jt['handle'].lower(), jt['reward'], _now())).rowcount
        if got: con.execute("UPDATE users SET bonus=COALESCE(bonus,0)+? WHERE user_id=?", (jt['reward'], uid))
    if not got: return answer_callback(cb['id'], 'You already claimed this reward.', True)
    answer_callback(cb['id'], f"+{jt['reward']} checks added!")
    t_, k_ = jt_detail(uid, i)
    if t_: safe_edit(cb, t_, k_)
    log(f"{P('ok')} <b>{sc('Join task done')}</b> {esc(jt['handle'])} ➛ +{jt['reward']}\n{_utag_id(uid)}")

def _task_caption(sid, verdict=''):
    with db() as con:
        s = con.execute("SELECT * FROM task_subs WHERE id=?", (sid,)).fetchone()
        t = con.execute("SELECT * FROM tasks WHERE id=?", (s['task_id'],)).fetchone()
        u = con.execute("SELECT * FROM users WHERE user_id=?", (s['user_id'],)).fetchone()
    handle = f"@{u['username']}" if u and u['username'] else 'no username'
    return "\n".join([bq(f"{E('pin')} {sc('Task proof')} #{sid}"), "",
        row('user', 'User', f"{esc(u['name'] if u else '')} ({esc(handle)})"),
        row('id', 'ID', f"<code>{s['user_id']}</code>"),
        row('pin', 'Task', esc(t['title'] if t else '?')),
        row('bolt', 'Reward', f"+{t['reward'] if t else 0} {sc('checks')}"), SEP,
        verdict or sc('Check the screenshot, then approve or reject.')])

def _task_submit(uid, chat, m, st):
    tid = st['task']; fid = m['photo'][-1]['file_id']
    with db() as con: t = con.execute("SELECT * FROM tasks WHERE id=? AND active=1", (tid,)).fetchone()
    if not t:
        STATE.pop(uid, None); tidy(chat, m['message_id'])
        return notice(chat, f"{E('err')} {sc('This task is no longer available.')}", ttl=8)
    if task_status(uid, tid) in ('approved', 'pending'):
        STATE.pop(uid, None); tidy(chat, m['message_id'])
        return notice(chat, f"{E('warn')} {sc('You already submitted this task.')}", ttl=8)
    with db() as con:
        sid = con.execute("INSERT INTO task_subs(task_id,user_id,file_id,status,created_at) VALUES(?,?,?,'pending',?)",
                          (tid, uid, fid, _now())).lastrowid
    STATE.pop(uid, None)
    markup = kb([btn('Approve', 'ok', style='success', callback_data=f"tkok:{sid}"),
                 btn('Reject', 'err', style='danger', callback_data=f"tkno:{sid}")])
    fwd = send_photo(OWNER_ID, fid, _task_caption(sid), markup) if OWNER_ID else None
    log_photo(fid, _plainify(_task_caption(sid)))
    sweep(chat)
    if fwd: tidy(chat, m['message_id'])
    send_message(chat, "\n".join([bq(f"{E('ok')} {sc('Proof received')}"), "",
        row('pin', 'Task', esc(t['title'])), row('time', 'Status', sc('Waiting for approval')), SEP,
        f"{E('bell')} {sc('You will get your checks here as soon as it is approved.')}"]),
        reply_markup=kb([btn('Tasks', 'pin', callback_data='tasks')], [btn('Main Menu', 'home', callback_data='back_menu')]))

def _review_task(cb, approve):
    uid = cb['from']['id']
    if not is_admin(uid): return answer_callback(cb['id'], 'Not allowed.', True)
    sid = int(cb['data'].split(':')[1]); dup = False
    with db() as con:
        s = con.execute("SELECT * FROM task_subs WHERE id=?", (sid,)).fetchone()
        t = con.execute("SELECT * FROM tasks WHERE id=?", (s['task_id'],)).fetchone() if s else None
        if s and approve and con.execute("SELECT 1 FROM task_subs WHERE task_id=? AND user_id=? AND status='approved' AND id!=?",
                                         (s['task_id'], s['user_id'], sid)).fetchone():
            dup = True
        status = 'approved' if (approve and not dup) else 'rejected'
        done = con.execute("UPDATE task_subs SET status=?, reviewed_at=? WHERE id=? AND status='pending'",
                           (status, _now(), sid)).rowcount if s else 0
        if done and status == 'approved' and t:
            con.execute("UPDATE users SET bonus=COALESCE(bonus,0)+? WHERE user_id=?", (t['reward'], s['user_id']))
    if not done: return answer_callback(cb['id'], 'Already reviewed.', True)
    target = s['user_id']
    if status == 'approved':
        ok = bool(send_message(target, "\n".join([bq(f"{E('party')} {sc('Task approved!')}"), "",
            row('pin', 'Task', esc(t['title'])), row('bolt', 'You Got', f"+{t['reward']} {sc('checks')}"),
            row('star', 'Bonus Balance', bonus_of(target))]), reply_markup=_go_free_kb()))
        verdict = f"{E('ok')} <b>{sc('Approved')}</b> — +{t['reward']} {sc('checks')}"
    else:
        ok = bool(send_message(target, "\n".join([bq(f"{E('err')} {sc('Task proof rejected')}"), "",
            row('pin', 'Task', esc(t['title'] if t else '?')),
            sc('Your proof could not be verified. You can submit it again.')]), reply_markup=_go_free_kb()))
        verdict = f"{E('err')} <b>{sc('Rejected')}</b>" + (f" ({sc('already rewarded')})" if dup else '')
    log(f"{P('ok') if status == 'approved' else P('err')} <b>{sc('Task ' + status)}</b> #{sid}\n{_utag_id(target)}")
    if not ok: verdict += f"\n{E('warn')} {sc('User could not be notified.')}"
    msg = cb.get('message') or {}
    _call('editMessageCaption', {'chat_id': msg['chat']['id'], 'message_id': msg['message_id'],
          'caption': _task_caption(sid, verdict), 'parse_mode': 'HTML',
          'reply_markup': json.dumps({'inline_keyboard': []})})
    answer_callback(cb['id'], 'Done.')

def admin_tasks_screen():
    with db() as con: ts = con.execute("SELECT * FROM tasks WHERE active=1 ORDER BY id DESC LIMIT 15").fetchall()
    with db() as con: pend = con.execute("SELECT COUNT(*) n FROM task_subs WHERE status='pending'").fetchone()['n']
    lines = [bq(f"{E('pin')} {sc('Tasks')}"), "", row('time', 'Pending Proofs', pend), SEP]
    if not ts: lines.append(sc('No active tasks.'))
    for t in ts: lines.append(f"#{t['id']} <b>{esc(t['title'])}</b> ➛ +{t['reward']} {sc('checks')}")
    rows = [[btn(f"Delete #{t['id']} {t['title'][:20]}", 'err', style='danger', callback_data=f"tkdel:{t['id']}")] for t in ts]
    rows += [[btn('Add Task', 'ok', style='success', callback_data='atkadd')], [btn('Admin Panel', 'admin', callback_data='admin')]]
    return "\n".join(lines), kb(*rows)

# ─────────────────────────── admin commands ────────────────────────────────
def _admin_command(uid, chat, m, text):
    parts = text.split(); cmd = parts[0].split('@')[0].lower(); a = parts[1:]
    usage = lambda s: notice(chat, "Usage: <code>" + s + "</code>", ttl=10)
    nf = lambda: notice(chat, f"{E('warn')} {sc('User not found. They must have started the bot.')}", ttl=8)
    known = ('/admin', '/stats', '/backup', '/restore', '/token', '/tokens', '/deltoken', '/tasks', '/givechecks',
             '/users', '/userinfo', '/premium', '/removepremium', '/setlimit', '/ban', '/unban', '/smtp', '/proxies', '/msg',
             '/words', '/addword', '/delword', '/groupreply', '/fscheck')
    if cmd not in known: return False
    tidy(chat, m['message_id'])
    if cmd == '/admin':
        show_panel(chat, admin_text(), admin_kb()); return True
    if cmd == '/stats':
        notice(chat, _admin_stats_text(), ttl=30); return True
    if cmd == '/backup':
        threading.Thread(target=backup_now, args=('manual', chat), daemon=True).start()
        notice(chat, f"{E('ok')} {sc('Backup is being sent.')}", ttl=6); return True
    if cmd == '/restore':
        STATE[uid] = {'k': 'restore'}
        remember(chat, send_message(chat, _restore_prompt())); return True
    if cmd == '/token':
        code, err = create_token(a)
        if code: notice(chat, token_created_text(code), ttl=60)
        elif err == 'exists': notice(chat, f"{E('warn')} {sc('That code already exists.')}", ttl=8)
        else: usage('/token [CODE] checks max_users [days]')
        return True
    if cmd == '/tokens':
        t_, k_ = admin_tokens_screen(); show_panel(chat, t_, k_); return True
    if cmd == '/deltoken':
        if len(a) != 1: usage('/deltoken CODE'); return True
        with db() as con: n = con.execute("UPDATE tokens SET active=0 WHERE code=?", (a[0].upper(),)).rowcount
        notice(chat, f"{E('ok')} {sc('Token deleted.')}" if n else f"{E('warn')} {sc('Token not found.')}", ttl=8); return True
    if cmd == '/tasks':
        t_, k_ = admin_tasks_screen(); show_panel(chat, t_, k_); return True
    if cmd == '/givechecks':
        if len(a) != 2 or not a[1].isdigit() or int(a[1]) < 1: usage('/givechecks @username number'); return True
        r = find_user(a[0])
        if not r: nf(); return True
        with db() as con: con.execute("UPDATE users SET bonus=COALESCE(bonus,0)+? WHERE user_id=?", (int(a[1]), r['user_id']))
        send_message(r['user_id'], "\n".join([bq(f"{E('party')} {sc('Bonus checks added!')}"), "",
            row('bolt', 'You Got', f"+{a[1]} {sc('checks')}"), row('star', 'Bonus Balance', bonus_of(r['user_id']))]),
            reply_markup=back_kb())
        notice(chat, f"{E('ok')} +{a[1]} {sc('checks for')} {esc(_label(r))}", ttl=10); return True
    if cmd == '/users':
        export_users(chat); return True
    if cmd == '/userinfo':
        if len(a) != 1: usage('/userinfo @username'); return True
        r = find_user(a[0])
        if r: notice(chat, _userinfo_text(r), ttl=30)
        else: nf()
        return True
    if cmd == '/premium':
        if len(a) not in (2, 3) or not a[1].isdigit() or int(a[1]) < 1 or (len(a) == 3 and a[2] not in PLANS):
            usage('/premium @username days [p100|p200|unl]'); return True
        r = find_user(a[0])
        if not r: nf(); return True
        key = a[2] if len(a) == 3 else 'unl'
        exp = grant(r['user_id'], key, int(a[1]), extend=False); ok = notify_premium(r['user_id'], key, exp)
        notice(chat, f"{E('star')} {sc('Premium granted to')} {esc(_label(r))} {sc('until')} {_dshort(exp)} ❗️\n"
               + (f"{E('bell')} {sc('User has been notified.')}" if ok else f"{E('warn')} {sc('Could not notify the user.')}"), ttl=15)
        log(f"{P('star')} <b>{sc('Premium granted')}</b>\n{_utag_id(r['user_id'])}\n{sc(PLANS[key]['name'])} · {sc('until')} {_dshort(exp)}")
        return True
    if cmd == '/removepremium':
        if len(a) != 1: usage('/removepremium @username'); return True
        r = find_user(a[0])
        if not r: nf(); return True
        with db() as con: con.execute("DELETE FROM premium WHERE user_id=?", (r['user_id'],))
        notice(chat, f"{E('ok')} {sc('Premium removed for')} {esc(_label(r))}", ttl=10); return True
    if cmd == '/setlimit':
        if len(a) != 2 or not (a[1].isdigit() or a[1].lower() == 'default'): usage('/setlimit @username number|default'); return True
        r = find_user(a[0])
        if not r: nf(); return True
        v = None if a[1].lower() == 'default' else int(a[1])
        with db() as con: con.execute("UPDATE users SET custom_limit=? WHERE user_id=?", (v, r['user_id']))
        shown = f"{v}/day" if v is not None else f"default ({FREE_DAILY}/day)"
        notice(chat, f"{E('ok')} {sc('Daily limit for')} {esc(_label(r))} ➛ {shown}", ttl=10); return True
    if cmd in ('/ban', '/unban'):
        if len(a) != 1: usage(cmd + ' @username'); return True
        r = find_user(a[0])
        if not r: nf(); return True
        if is_admin(r['user_id']): notice(chat, f"{E('warn')} {sc('You cannot ban an admin.')}", ttl=6); return True
        with db() as con: con.execute("UPDATE users SET banned=? WHERE user_id=?", (1 if cmd == '/ban' else 0, r['user_id']))
        notice(chat, f"{E('ok')} {esc(_label(r))} ➛ {sc('banned') if cmd == '/ban' else sc('unbanned')}", ttl=10)
        log(f"{P('ban')} <b>{sc('Banned') if cmd == '/ban' else sc('Unbanned')}</b>\n{_utag_id(r['user_id'])}"); return True
    if cmd == '/fscheck':
        threading.Thread(target=lambda: notice(chat, fs_diag(), ttl=90), daemon=True).start(); return True
    if cmd == '/words':
        ws = [r['word'] for r in gr_words()]
        notice(chat, f"{E('pin')} <b>{sc('Trigger words')}</b> ({sc('auto reply')} "
                     f"{sc('on') if gr_global_on() else sc('off')})\n" + (", ".join(f"<code>{esc(w)}</code>" for w in ws) or sc('None')), ttl=30); return True
    if cmd == '/addword':
        if not a: usage('/addword word, another word'); return True
        notice(chat, f"{E('ok')} {gr_add_words(' '.join(a))} {sc('word(s) added.')}", ttl=8); return True
    if cmd == '/delword':
        if not a: usage('/delword word'); return True
        notice(chat, f"{E('ok')} {sc('Removed.')}" if gr_del_word(word=' '.join(a)) else f"{E('warn')} {sc('Word not found.')}", ttl=8); return True
    if cmd == '/groupreply':
        if len(a) != 1 or a[0].lower() not in ('on', 'off'): usage('/groupreply on|off'); return True
        setting_set('group_reply', '1' if a[0].lower() == 'on' else '0')
        notice(chat, f"{E('ok')} {sc('Group auto replies')} ➛ {sc(a[0].lower())}", ttl=8); return True
    if cmd in ('/smtp', '/proxies'):
        threading.Thread(target=lambda: notice(chat, smtp_report(), ttl=40), daemon=True).start(); return True
    if cmd == '/msg':
        p3 = text.split(maxsplit=2)
        if len(p3) != 3: usage('/msg @username your message'); return True
        r = find_user(p3[1])
        if not r: nf(); return True
        ok = bool(send_message(r['user_id'], p3[2], parse_mode=None))
        notice(chat, (f"{E('ok')} {sc('Message delivered to')} " if ok else f"{E('err')} {sc('Could not deliver to')} ") + esc(_label(r)), ttl=10)
        return True
    return False

def _handle_state_message(uid, chat, m, st):
    k = st['k']; text = (m.get('text') or '').strip(); mid = m['message_id']
    if k == 'shot':
        if m.get('photo'): _pay_submit(uid, chat, m, st)
        else:
            tidy(chat, mid)
            notice(chat, f"{E('warn')} {sc('Please send the screenshot as a photo, or /cancel to stop.')}", ttl=6)
    elif k == 'bc' and is_admin(uid):
        with db() as con: n = con.execute("SELECT COUNT(*) n FROM users WHERE banned=0").fetchone()['n']
        STATE[uid] = {'k': 'bcok', 'src': (chat, mid)}
        sweep(chat)
        remember(chat, send_message(chat, "\n".join([
            bq(f"{E('channel')} {sc('Confirm broadcast')}"), "",
            row('group', 'Recipients', n), SEP, sc('Send this message to every user?')]),
            reply_markup=kb([btn('Send', 'ok', style='success', callback_data='abc_go'),
                             btn('Cancel', 'err', style='danger', callback_data='abc_no')])))
    elif k == 'dm_t' and is_admin(uid):
        tidy(chat, mid)
        r = find_user(text) if text else None
        if not r: return notice(chat, f"{E('warn')} {sc('User not found. They must have started the bot. Try again or /cancel.')}", ttl=8)
        sweep(chat); STATE[uid] = {'k': 'dm_x', 'to': r['user_id'], 'label': _label(r)}
        remember(chat, send_message(chat, f"{E('pin')} {sc('Now send the message for')} {esc(_label(r))}"))
    elif k == 'dm_x' and is_admin(uid):
        tidy(chat, mid); STATE.pop(uid, None); sweep(chat)
        ok = bool(send_message(st['to'], text, parse_mode=None)) if text else False
        notice(chat, (f"{E('ok')} {sc('Message delivered to')} " if ok else f"{E('err')} {sc('Could not deliver to')} ") + esc(st['label']), ttl=10)
    elif k == 'restore' and is_admin(uid):
        doc = m.get('document'); tidy(chat, mid)
        if not doc:
            return notice(chat, f"{E('warn')} {sc('Send the backup file as a document, or /cancel to stop.')}", ttl=8)
        if (doc.get('file_size') or 0) > 20 * 1024 * 1024:
            return notice(chat, f"{E('err')} {sc('File is too big (max 20 MB).')}", ttl=8)
        STATE.pop(uid, None); sweep(chat)
        wait_mid = send_message(chat, f"{E('spin')} {sc('Restoring backup...')}")
        data = _download_file(doc['file_id'])
        ok, err = restore_from_bytes(data) if data else (False, 'Could not download the file.')
        if wait_mid: _del(chat, wait_mid)
        if ok:
            notice(chat, f"{E('ok')} <b>{sc('Backup restored')}</b>\n{sc('Users, premium, payments and logs were loaded.')}", ttl=20)
            log(f"{P('ok')} <b>{sc('Backup restored')}</b> ‣ {esc(doc.get('file_name') or '')}")
        else:
            notice(chat, f"{E('err')} {sc('Restore failed')}: {esc(err)}\n{sc('Your current data was not changed.')}", ttl=15)
    elif k == 'redeem':
        tidy(chat, mid)
        if not text: return
        if _redeem_locked(uid):
            return notice(chat, f"{E('ban')} {sc('Too many wrong codes. Try again in 10 minutes.')}", ttl=8)
        status, val = redeem_token(uid, text)
        if status == 'ok':
            STATE.pop(uid, None); _RFAIL.pop(uid, None)
            show_panel(chat, "\n".join([bq(f"{E('party')} {sc('Code redeemed!')}"), "",
                row('bolt', 'Added', f"+{val} {sc('checks')}"), row('star', 'Bonus Balance', bonus_of(uid))]), _go_free_kb())
        else:
            if status == 'invalid': _RFAIL.setdefault(uid, []).append(time.time())
            msg = {'invalid': 'This code is invalid.', 'expired': 'This code has expired.',
                   'used': 'You already used this code.', 'exhausted': 'This code has reached its limit.'}[status]
            notice(chat, f"{E('err')} {sc(msg)}\n{sc('Send another code or /cancel.')}", ttl=8)
    elif k == 'tshot':
        if m.get('photo'): _task_submit(uid, chat, m, st)
        else:
            tidy(chat, mid)
            notice(chat, f"{E('warn')} {sc('Please send the proof as a photo, or /cancel to stop.')}", ttl=6)
    elif k == 'tkn' and is_admin(uid):
        tidy(chat, mid); code, err = create_token(text.split())
        if not code:
            return notice(chat, f"{E('warn')} " + (sc('That code already exists.') if err == 'exists'
                          else sc('Wrong format. Example: 50 10 7')), ttl=8)
        STATE.pop(uid, None); sweep(chat)
        show_panel(chat, token_created_text(code), kb([btn('Tokens', 'lock', callback_data='atokens')],
                                                      [btn('Admin Panel', 'admin', callback_data='admin')]))
    elif k == 'tk_t' and is_admin(uid):
        tidy(chat, mid)
        if not text: return
        STATE[uid] = {'k': 'tk_d', 'title': text[:60]}; sweep(chat)
        remember(chat, send_message(chat, f"{E('pin')} {sc('Now send the task description (include the link).')}\n{sc('Send /cancel to stop.')}"))
    elif k == 'tk_d' and is_admin(uid):
        tidy(chat, mid)
        if not text: return
        STATE[uid] = {'k': 'tk_r', 'title': st['title'], 'desc': text[:800]}; sweep(chat)
        remember(chat, send_message(chat, f"{E('bolt')} {sc('How many checks should this task give? Send a number.')}"))
    elif k == 'gw_add' and is_admin(uid):
        tidy(chat, mid)
        if not text: return
        n = gr_add_words(text); STATE.pop(uid, None); sweep(chat)
        notice(chat, f"{E('ok')} {n} {sc('word(s) added.')}", ttl=5)
        t_, k_ = gr_screen(); show_panel(chat, t_, k_)
    elif k == 'tk_r' and is_admin(uid):
        tidy(chat, mid)
        if not text.isdigit() or int(text) < 1:
            return notice(chat, f"{E('warn')} {sc('Send a number like 25.')}", ttl=6)
        with db() as con:
            con.execute("INSERT INTO tasks(title,description,reward,active,created_at) VALUES(?,?,?,1,?)",
                        (st['title'], st['desc'], int(text), _now()))
        STATE.pop(uid, None); sweep(chat)
        t_, k_ = admin_tasks_screen(); show_panel(chat, t_, k_)
    # 'bcok' waits for the buttons; other messages are ignored

# ─────────────────────────── callbacks ─────────────────────────────────────
def _handle_callback(cb):
    """True = fully handled here.  False = left for the core menu (modes / main menu)."""
    frm = cb.get('from', {}); uid = frm.get('id'); data = cb.get('data', '') or ''
    msg = cb.get('message') or {}; chat = msg.get('chat', {}).get('id'); mid = msg.get('message_id')
    register(frm)
    if is_banned(uid) and not is_admin(uid):
        answer_callback(cb['id'], 'Access disabled.', True); return True
    # force-subscribe gate (admins skip it); the Verify button forces a fresh membership check
    verify = (data == 'fs_check')
    miss, banned, unk = fs_state(uid, fresh=verify)
    if miss or unk:
        answer_callback(cb['id'], ('You have not joined all the chats yet.' if miss else
                                   'Could not verify right now. Please try again in a moment.') if verify else None, verify)
        safe_edit(cb, fs_text(miss, unk), fs_kb(miss, unk)); return True
    if not banned: credit_referral(uid)
    if verify:
        answer_callback(cb['id'], 'Verified!')
        STATE.pop(uid, None)
        if chat: sweep(chat, keep=mid); _CB[chat] = (mid, bool(msg.get('photo'))); send_welcome(chat)
        return True
    if data.startswith('jv:') and data[3:].isdigit():
        _claim_join(cb, int(data[3:])); return True
    if data in ('mode_single', 'mode_bulk', 'back_menu'):
        STATE.pop(uid, None)
        if chat: sweep(chat, keep=mid)
        if data == 'back_menu': _CB[chat] = (mid, bool(msg.get('photo')))
        return False
    admin_data = data in ('admin', 'astats', 'ausers', 'apremium', 'abroadcast', 'aexport', 'aban', 'auserinfo',
                          'amsg', 'abc_go', 'abc_no', 'acheck', 'abackup', 'arestore', 'atoken', 'atokens', 'atasks', 'atkadd',
                          'agr', 'agrall', 'gradd', 'grdel', 'afscheck') \
                 or data.startswith(('payok:', 'payno:', 'tkok:', 'tkno:', 'tkdel:', 'tokdel:', 'bnu:', 'bni:', 'grt:', 'gwd:'))
    if admin_data and not is_admin(uid):
        answer_callback(cb['id'], 'Not allowed.', True); return True
    if data.startswith(('bnu:', 'bni:')):
        _ban_review(cb, data.startswith('bnu:')); return True
    if data.startswith('payok:') or data.startswith('payno:'):
        _review(cb, data.startswith('payok:')); return True
    if data.startswith(('tkok:', 'tkno:')):
        _review_task(cb, data.startswith('tkok:')); return True
    if not data.startswith(('paid:', 'tsub:')): answer_callback(cb['id'])      # those two may show an alert, so they answer themselves
    if data not in ('abc_go', 'abc_no'): STATE.pop(uid, None)      # leaving a screen cancels any open input step
    if data == 'buy':
        STATE.pop(uid, None); sweep(chat, keep=mid); safe_edit(cb, plans_text(), plans_kb())
    elif data.startswith('plan:') and data[5:] in PLANS:
        if not UPI_ID:
            safe_edit(cb, "\n".join([bq(f"{E('warn')} {sc('Payments are not available right now')}"), "",
                                     sc('Please contact the admin.')]), back_kb()); return True
        key = data[5:]; p = PLANS[key]; lim = sc('Unlimited') if p['limit'] is None else f"{p['limit']} / {sc('day')}"
        caption = "\n".join([
            bq(f"{E('pay')} {sc('Pay')} ₹{p['price']} ➛ {sc(p['name'])}"), "",
            row('bank', 'UPI ID', f"<code>{esc(UPI_ID)}</code>"), row('money', 'Amount', f"₹{p['price']}"),
            row('bolt', 'Limit', lim), row('calendar', 'Validity', f"{p['days']} {sc('days')}"), SEP,
            f"1️⃣ {sc('Scan this QR with any UPI app')}", f"2️⃣ {sc('Pay the exact amount')}",
            f"3️⃣ {sc('Tap the button below and send the screenshot')}"])
        markup = kb([btn("I've Paid — Send Screenshot", 'ok', style='success', callback_data=f"paid:{key}")],
                    [btn('Back To Plans', 'home', callback_data='buy')])
        sweep(chat)
        qr = make_qr(upi_link(p['price'], p['name']))
        if qr: sent = send_photo(chat, qr, caption, markup)
        else:  sent = send_message(chat, caption + f"\n\n{E('warn')} {sc('QR is unavailable, please pay to the UPI ID above.')}", reply_markup=markup)
        remember(chat, sent); _del(chat, mid)
    elif data.startswith('paid:') and data[5:] in PLANS:
        if pending_payments(uid) >= MAX_PENDING:
            answer_callback(cb['id'], 'You already have pending payments. Please wait for approval.', True); return True
        answer_callback(cb['id'])
        STATE[uid] = {'k': 'shot', 'plan': data[5:]}
        remember(chat, send_message(chat, f"{E('camera')} {sc('Send your payment screenshot now as a photo.')}\n{sc('Send /cancel to stop.')}"))
    elif data == 'mypremium':
        t, has = _my_premium_text(uid)
        safe_edit(cb, t, back_kb([btn('Extend Premium' if has else 'Buy Premium', 'pay', style='primary', callback_data='buy')]))
    elif data == 'api':
        t, k = api_screen(uid); safe_edit(cb, t, k)
    elif data == 'apik_new':
        if not api_allowed(uid) or api_key_info(uid): t, k = api_screen(uid); safe_edit(cb, t, k)
        else: safe_edit(cb, api_new_key_text(api_key_create(uid)), back_kb([btn('API Access', 'link', callback_data='api')]))
    elif data == 'apik_help':
        safe_edit(cb, api_help_text(), back_kb([btn('API Access', 'link', callback_data='api')]))
    elif data.startswith('apik_c:'):
        act = data[7:]
        txt = 'Make a new key? The old key stops working right away.' if act == 'regen' else 'Revoke your key? Scripts using it will stop working.'
        safe_edit(cb, f"{E('warn')} <b>{sc(txt)}</b>", kb([btn('Yes', 'ok', style='danger', callback_data='apik_go:' + act),
                                                         btn('Cancel', 'err', callback_data='api')]))
    elif data.startswith('apik_go:'):
        if data[8:] == 'regen' and api_allowed(uid):
            safe_edit(cb, api_new_key_text(api_key_create(uid)), back_kb([btn('API Access', 'link', callback_data='api')]))
        else:
            api_key_revoke(uid); t, k = api_screen(uid); safe_edit(cb, t, k)
    elif data == 'mystats':
        key, exp = plan_info(uid); r = get_user(uid)
        safe_edit(cb, "\n".join([bq(f"{E('stats')} {sc('Your statistics')}"), "",
            row('box', 'Total Checked', total_checks(uid)), row('mail', 'Today', _lim_txt(uid)),
            row('star', 'Plan', sc(PLANS[key]['name']) if key else sc('Free')),
            row('calendar', 'Joined', _dshort(r['joined_at']) if r else '-')]
            + ([row('link', 'API Checks', api_stats(uid)['total']['checked'])] if api_key_info(uid) else [])), back_kb())
    elif data == 'admin':   safe_edit(cb, admin_text(), admin_kb())
    elif data == 'astats':  safe_edit(cb, _admin_stats_text(), admin_kb())
    elif data == 'ausers':
        with db() as con:
            rs = con.execute("SELECT * FROM users ORDER BY joined_at DESC LIMIT 25").fetchall()
            n = con.execute("SELECT COUNT(*) n FROM users").fetchone()['n']
        lines = [bq(f"{E('group')} {sc('Latest 25 users')} ({n} {sc('total')})"), ""]
        lines += [f"{E('user')} {esc(_label(r))} ➛ <code>{r['user_id']}</code>" for r in rs]
        safe_edit(cb, "\n".join(lines), admin_kb())
    elif data == 'apremium':
        with db() as con:
            rs = con.execute("SELECT u.user_id,u.username,u.name,p.plan,p.expires_at FROM premium p JOIN users u ON u.user_id=p.user_id "
                             "WHERE p.expires_at>? ORDER BY p.expires_at", (_now(),)).fetchall()
        lines = [bq(f"{E('star')} {sc('Active premium users')}"), ""]
        if not rs: lines.append(sc('None yet.'))
        for r in rs[:40]:
            lines.append(f"{E('star')} {esc(_label(r))} ➛ {sc(PLANS[r['plan']]['name'])} · {_dshort(r['expires_at'])}")
        safe_edit(cb, "\n".join(lines), admin_kb())
    elif data == 'aexport':
        export_users(chat)
    elif data == 'acheck':
        safe_edit(cb, check_report_text(), kb([btn('Refresh', 'spin', callback_data='acheck')],
                                              [btn('Admin Panel', 'admin', callback_data='admin')]))
    elif data == 'abackup':
        threading.Thread(target=backup_now, args=('manual', chat), daemon=True).start()
        notice(chat, f"{E('ok')} {sc('Backup is being sent.')}", ttl=6)
    elif data == 'arestore':
        STATE[uid] = {'k': 'restore'}
        remember(chat, send_message(chat, _restore_prompt()))
    elif data == 'free':
        sweep(chat, keep=mid); safe_edit(cb, free_text(uid), free_kb())
    elif data == 'redeem':
        sweep(chat, keep=mid); STATE[uid] = {'k': 'redeem'}
        safe_edit(cb, redeem_prompt(), kb([btn('Back', 'home', callback_data='free')]))
    elif data == 'refer':
        safe_edit(cb, refer_text(uid), refer_kb(uid))
    elif data == 'tasks':
        sweep(chat, keep=mid); t_, k_ = tasks_screen(uid); safe_edit(cb, t_, k_)
    elif data.startswith('jt:') and data[3:].isdigit():
        t_, k_ = jt_detail(uid, int(data[3:]))
        if t_: safe_edit(cb, t_, k_)
    elif data.startswith('task:') and data[5:].isdigit():
        t_, k_ = task_detail(uid, int(data[5:]))
        if t_: safe_edit(cb, t_, k_)
        else: notice(chat, f"{E('err')} {sc('This task is no longer available.')}", ttl=6)
    elif data.startswith('tsub:') and data[5:].isdigit():
        tid = int(data[5:])
        if task_status(uid, tid) in ('approved', 'pending'):
            answer_callback(cb['id'], 'You already submitted this task.', True); return True
        with db() as con: ok_t = con.execute("SELECT 1 FROM tasks WHERE id=? AND active=1", (tid,)).fetchone()
        if not ok_t:
            answer_callback(cb['id'], 'Task is no longer available.', True); return True
        answer_callback(cb['id'])
        STATE[uid] = {'k': 'tshot', 'task': tid}
        remember(chat, send_message(chat, f"{E('camera')} {sc('Send your proof screenshot now as a photo.')}\n{sc('Send /cancel to stop.')}"))
    elif data == 'atoken':
        STATE[uid] = {'k': 'tkn'}; remember(chat, send_message(chat, token_prompt()))
    elif data == 'atokens':
        t_, k_ = admin_tokens_screen(); safe_edit(cb, t_, k_)
    elif data.startswith('tokdel:'):
        with db() as con: con.execute("UPDATE tokens SET active=0 WHERE code=?", (data[7:],))
        t_, k_ = admin_tokens_screen(); safe_edit(cb, t_, k_)
    elif data == 'atasks':
        t_, k_ = admin_tasks_screen(); safe_edit(cb, t_, k_)
    elif data == 'atkadd':
        STATE[uid] = {'k': 'tk_t'}
        remember(chat, send_message(chat, f"{E('pin')} {sc('Send the task title (example: Watch our video).')}\n{sc('Send /cancel to stop.')}"))
    elif data.startswith('tkdel:') and data[6:].isdigit():
        with db() as con: con.execute("UPDATE tasks SET active=0 WHERE id=?", (int(data[6:]),))
        t_, k_ = admin_tasks_screen(); safe_edit(cb, t_, k_)
    elif data == 'afscheck':
        threading.Thread(target=lambda: notice(chat, fs_diag(), ttl=90), daemon=True).start()
    elif data == 'agr':
        t_, k_ = gr_screen(); safe_edit(cb, t_, k_)
    elif data == 'agrall':
        setting_set('group_reply', '0' if gr_global_on() else '1')
        t_, k_ = gr_screen(); safe_edit(cb, t_, k_)
    elif data == 'gradd':
        STATE[uid] = {'k': 'gw_add'}
        remember(chat, send_message(chat, f"{E('pin')} {sc('Send the words to add, separated by commas or new lines.')}\n"
                                          f"{sc('Example')}: <code>hi2 mail, tg fake mail</code>\n{sc('Send /cancel to stop.')}"))
    elif data == 'grdel':
        t_, k_ = gr_del_screen(); safe_edit(cb, t_, k_)
    elif data.startswith('gwd:') and data[4:].isdigit():
        gr_del_word(wid=int(data[4:])); t_, k_ = gr_del_screen(); safe_edit(cb, t_, k_)
    elif data.startswith('grt:') and data[4:].lstrip('-').isdigit():
        cid = int(data[4:])
        with db() as con: r = con.execute("SELECT enabled, title FROM group_settings WHERE chat_id=?", (cid,)).fetchone()
        if r: gr_set_group(cid, not r['enabled'], r['title'] or '')
        t_, k_ = gr_screen(); safe_edit(cb, t_, k_)
    elif data == 'aban':
        safe_edit(cb, "\n".join([bq(f"{E('ban')} {sc('Ban / unban')}"), "", "<code>/ban @username</code>", "<code>/unban @username</code>"]), admin_kb())
    elif data == 'auserinfo':
        safe_edit(cb, _admin_help_text(), admin_kb())
    elif data == 'abroadcast':
        STATE[uid] = {'k': 'bc'}
        remember(chat, send_message(chat, f"{E('channel')} {sc('Send the message to broadcast to all users.')}\n"
                                          f"{sc('Text, photo or any media works.')} {sc('Send /cancel to stop.')}"))
    elif data == 'amsg':
        STATE[uid] = {'k': 'dm_t'}
        remember(chat, send_message(chat, f"{E('mail')} {sc('Send the @username or numeric ID of the person to message.')}\n{sc('Send /cancel to stop.')}"))
    elif data == 'abc_go':
        st = STATE.pop(uid, None)
        if not st or st.get('k') != 'bcok': return True
        sweep(chat)
        smid = send_message(chat, f"{E('spin')} {sc('Broadcasting...')}")
        threading.Thread(target=_broadcast_job, args=(chat, st['src'], smid), daemon=True).start()
    elif data == 'abc_no':
        st = STATE.pop(uid, None); sweep(chat)
        if st and st.get('src'): _del(*st['src'])
        notice(chat, f"{E('err')} {sc('Broadcast cancelled.')}", ttl=5)
    else:
        return False
    return True

# ─────────────────────────── group auto-reply ──────────────────────────────
# In groups the bot is silent, EXCEPT when someone writes one of the trigger words
# (hi2, fake mail, telegmail ...): then it points them to the bot. Admins can switch this off
# per group (/stopreply in the group, or the admin panel) and edit the word list.
_GR = {'regex': None, 'ts': 0.0, 'groups': {}}
_GR_LAST_CHAT, _GR_LAST_USER = {}, {}

def setting_get(key, default=''):
    with db() as con: r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r['value'] if r else default

def setting_set(key, value):
    with db() as con: con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))

def gr_global_on(): return setting_get('group_reply', '1') == '1'

def gr_words():
    with db() as con: return con.execute("SELECT id, word FROM trigger_words ORDER BY word").fetchall()

def gr_add_words(text):
    n = 0
    with db() as con:
        for w in _re.split(r'[,\n]+', (text or '').lower()):
            w = ' '.join(w.split())
            if 2 <= len(w) <= 40 and con.execute("INSERT OR IGNORE INTO trigger_words(word) VALUES(?)", (w,)).rowcount: n += 1
    _GR['ts'] = 0.0; return n

def gr_del_word(wid=None, word=None):
    with db() as con:
        n = (con.execute("DELETE FROM trigger_words WHERE id=?", (wid,)) if wid is not None
             else con.execute("DELETE FROM trigger_words WHERE word=?", (' '.join((word or '').lower().split()),))).rowcount
    _GR['ts'] = 0.0; return n

def _gr_regex():
    """One compiled pattern for all words (whole words only, so 'hi2' does not match 'chi2x'). None = no words."""
    if time.time() - _GR['ts'] < 30: return _GR['regex']
    pats = [r'(?<![a-z0-9])' + r'\s+'.join(_re.escape(p) for p in r['word'].split()) + r'(?![a-z0-9])'
            for r in gr_words() if r['word'].strip()]
    _GR['regex'] = _re.compile('|'.join(pats), _re.I) if pats else None
    _GR['ts'] = time.time(); return _GR['regex']

def gr_group(chat_id, title=''):
    """Is auto-reply on for this group? (the group is registered the first time the bot sees it)"""
    c = _GR['groups'].get(chat_id)
    if c and time.time() - c[1] < 30: return c[0]
    with db() as con:
        r = con.execute("SELECT enabled FROM group_settings WHERE chat_id=?", (chat_id,)).fetchone()
        if not r:
            con.execute("INSERT OR IGNORE INTO group_settings(chat_id,title,enabled,added_at) VALUES(?,?,1,?)", (chat_id, title, _now()))
        en = bool(r['enabled']) if r else True
    _GR['groups'][chat_id] = (en, time.time()); return en

def gr_set_group(chat_id, enabled, title=''):
    with db() as con:
        con.execute("INSERT OR IGNORE INTO group_settings(chat_id,title,enabled,added_at) VALUES(?,?,?,?)", (chat_id, title, int(enabled), _now()))
        con.execute("UPDATE group_settings SET enabled=? WHERE chat_id=?", (int(enabled), chat_id))
    _GR['groups'].pop(chat_id, None)

def _chat_admin(chat, uid):
    r = _call('getChatMember', {'chat_id': chat, 'user_id': uid}, timeout=10)
    return (r.get('result') or {}).get('status') in ('creator', 'administrator')

def _handle_group_message(m):
    chat = m['chat']['id']; title = m['chat'].get('title') or ''
    frm = m.get('from') or {}; uid = frm.get('id')
    if not uid or frm.get('is_bot'): return
    text = (m.get('text') or m.get('caption') or '').strip()
    if not text: return
    me = bot_username()
    if text.startswith('/'):                       # the only commands the bot obeys in a group
        name, _s, tag = text.split()[0][1:].partition('@')
        if tag and tag.lower() != me.lower(): return              # meant for another bot
        if name.lower() in ('stopreply', 'startreply') and (is_admin(uid) or _chat_admin(chat, uid)):
            on = name.lower() == 'startreply'; gr_set_group(chat, on, title)
            send_message(chat, f"{E('ok') if on else E('ban')} " + ("Auto replies are now ON in this group." if on else
                         "Auto replies are now OFF in this group. Send /startreply to turn them back on."),
                         reply_parameters=json.dumps({'message_id': m['message_id'], 'allow_sending_without_reply': True}))
        return
    if not me or not gr_global_on() or not gr_group(chat, title): return
    rx = _gr_regex()
    if not rx or not rx.search(text): return
    now = time.time()
    if now - _GR_LAST_CHAT.get(chat, 0) < GROUP_CHAT_COOLDOWN or now - _GR_LAST_USER.get((chat, uid), 0) < GROUP_USER_COOLDOWN: return
    if len(_GR_LAST_USER) > 5000: _GR_LAST_USER.clear()
    _GR_LAST_CHAT[chat] = now; _GR_LAST_USER[(chat, uid)] = now
    link = f"https://t.me/{me}"
    send_message(chat, f'{E("mail")} Use <a href="{link}">Erebus Fake Mail checker</a>\n{E("bot")} @{esc(me)}',
                 reply_markup=kb([btn('Open Bot', 'mail', url=link)]),
                 reply_parameters=json.dumps({'message_id': m['message_id'], 'allow_sending_without_reply': True}))

def gr_screen():
    ws = gr_words(); on = gr_global_on()
    with db() as con: gs = con.execute("SELECT * FROM group_settings ORDER BY added_at DESC LIMIT 15").fetchall()
    lines = [bq(f"{E('group')} {sc('Group replies')}"), "",
             row('bolt', 'All Groups', sc('On') if on else sc('Off')),
             row('pin', 'Trigger Words', ', '.join(f"<code>{esc(r['word'])}</code>" for r in ws) or sc('None')), SEP]
    if gs:
        lines.append(f"{E('group')} <b>{sc('Groups the bot has seen')}</b>")
        lines += [f"{'✅' if g['enabled'] else '⏸'} {esc(g['title'] or g['chat_id'])}" for g in gs]
    else:
        lines.append(sc('No group seen yet. The bot lists a group after it sees a message there.'))
    lines += [SEP, f"{E('pin')} {sc('In a group, an admin can also send /stopreply or /startreply.')}"]
    rows = [[btn('Turn All Off' if on else 'Turn All On', 'ban' if on else 'ok', callback_data='agrall')],
            [btn('Add Words', 'ok', callback_data='gradd'), btn('Remove Words', 'err', callback_data='grdel')]]
    rows += [[btn(f"{'Stop' if g['enabled'] else 'Start'} · {(g['title'] or str(g['chat_id']))[:24]}", 'group',
                  callback_data=f"grt:{g['chat_id']}")] for g in gs]
    rows.append([btn('Admin Panel', 'admin', callback_data='admin')])
    return "\n".join(lines), kb(*rows)

def gr_del_screen():
    ws = gr_words()
    lines = [bq(f"{E('pin')} {sc('Remove trigger words')}"), "",
             sc('Tap a word to delete it.') if ws else sc('No words left. Add some or the bot will never reply.')]
    rows = [[btn(f"Delete {r['word']}", 'err', style='danger', callback_data=f"gwd:{r['id']}")] for r in ws]
    rows.append([btn('Back', 'home', callback_data='agr')])
    return "\n".join(lines), kb(*rows)

# ─────────────────────────── messages ──────────────────────────────────────
def _handle_message(m):
    """True = fully handled here.  False = plain text / /start for the core loop."""
    frm = m.get('from', {}); uid = frm.get('id'); chat = m.get('chat', {}).get('id')
    if m.get('chat', {}).get('type') in ('group', 'supergroup'):     # groups: silent, except the keyword reply
        try: _handle_group_message(m)
        except Exception as e: print(f"{spy28}[!] group msg: {e}{reset}")
        return True
    if not uid or m.get('chat', {}).get('type') != 'private': return True
    text = (m.get('text') or '').strip(); mid = m['message_id']
    ref = None
    if text.startswith('/start'):                 # /start ref_<userid>  (referral link)
        pp = text.split()
        if len(pp) > 1 and pp[1].startswith('ref_') and pp[1][4:].isdigit(): ref = int(pp[1][4:])
    register(frm, ref)
    if is_banned(uid) and not is_admin(uid):
        if text == '/start': tidy(chat, mid)
        notice(chat, f"{E('ban')} {sc('Your access has been disabled.')}", ttl=15); return True
    if not fs_guard_message(uid, chat, mid): return True       # must join the required chats first
    cmd = text.split()[0].split('@')[0].lower() if text.startswith('/') else ''
    if cmd in ('/start', '/help'):
        STATE.pop(uid, None); tidy(chat, mid); sweep(chat)
        MODE.pop(chat, None)
        send_welcome(chat); return True
    if cmd == '/cancel':
        st = STATE.pop(uid, None); tidy(chat, mid); sweep(chat)
        if st and st.get('src'): _del(*st['src'])
        if st:
            notice(chat, f"{E('err')} {sc('Cancelled.')}", ttl=5)
            if st['k'] == 'shot': send_welcome(chat)
        return True
    if cmd == '/api':
        tidy(chat, mid); STATE.pop(uid, None); sweep(chat)
        old = _PANEL.pop(chat, None)
        if old: _del(chat, old)
        t, k = api_screen(uid); _PANEL[chat] = send_message(chat, t, reply_markup=k); return True
    if cmd in ('/premium', '/buy', '/plan') and not (is_admin(uid) and len(text.split()) > 1):
        tidy(chat, mid); STATE.pop(uid, None); sweep(chat)
        old = _PANEL.pop(chat, None)
        if old: _del(chat, old)
        _PANEL[chat] = send_message(chat, plans_text(), reply_markup=plans_kb()); return True
    if cmd and is_admin(uid):
        if _admin_command(uid, chat, m, text): return True
    st = STATE.get(uid)
    if st: _handle_state_message(uid, chat, m, st); return True
    if m.get('photo') or m.get('document') or m.get('sticker'):
        tidy(chat, mid); return True
    if cmd:                                       # unknown command -> ignore quietly
        tidy(chat, mid); return True
    if text:
        with _tl: _LAST[chat] = mid               # processed (and tidied) by process_single / process_bulk
    return False

# ─────────────────────────── core loop ─────────────────────────────────────
MODE = {}       # chat -> 'single' | 'bulk'

def _core_callback(cb):
    data = cb.get('data', '') or ''; msg = cb.get('message') or {}
    chat = msg.get('chat', {}).get('id'); mid = msg.get('message_id')
    answer_callback(cb.get('id'))
    if data == 'back_menu':
        MODE.pop(chat, None); send_welcome(chat)
    elif data == 'mode_single':
        MODE[chat] = 'single'; _PANEL[chat] = mid; send_single_prompt(chat, mid)
    elif data == 'mode_bulk':
        MODE[chat] = 'bulk'; _PANEL[chat] = mid; send_bulk_prompt(chat, mid)

def _core_message(m):
    chat = m['chat']['id']; text = (m.get('text') or '').strip()
    if not text: return
    mode = MODE.get(chat)
    if mode is None:                              # no mode picked yet: several tokens -> bulk, otherwise single
        mode = 'bulk' if len([t for t in _re.split(r'[,\s]+', text) if t]) > 1 else 'single'
    if mode == 'bulk': process_bulk(chat, text)
    else:              process_single(chat, text)

def _poll(offset=None):
    """getUpdates that reports API errors instead of silently returning nothing."""
    try:
        r = _SESS.get(f"{API_URL}/getUpdates", params={'timeout': 25, 'offset': offset,
                      'allowed_updates': json.dumps(['message', 'callback_query', 'chat_member'])}, timeout=35).json()
    except Exception as e:
        print(f"{spy28}[!] network: {e}{reset}"); time.sleep(2); return []
    if not r.get('ok'):
        print(f"{spy28}[!] getUpdates failed: {r.get('description')}{reset}")
        if r.get('error_code') == 409:
            print(f"{spy28}[!] ANOTHER copy of this bot is running with the same token - stop the old one.{reset}")
        time.sleep(3); return []
    return r.get('result', [])

# Updates are handled in parallel, but one user's updates always run in order (same lane).
# A slow action (a payment photo, a broadcast, a bulk check) therefore never delays anybody else.
LANES = max(2, _env_int('LANES', 16))
_LANE_POOLS = [ThreadPoolExecutor(1) for _ in range(LANES)]
_ANS_POOL = ThreadPoolExecutor(6)          # answers button presses at once, before the real work starts
# buttons whose handler may show a pop-up alert answer for themselves; every other button is answered instantly
_NO_PREANSWER = ('fs_check', 'jv:', 'bnu:', 'bni:', 'payok:', 'payno:', 'tkok:', 'tkno:', 'paid:', 'tsub:')

def _update_key(u):
    for k in ('callback_query', 'message'):
        if k in u: return (u[k].get('from') or {}).get('id') or (u[k].get('chat') or {}).get('id') or 0
    cm = u.get('chat_member')
    return (((cm or {}).get('new_chat_member') or {}).get('user') or {}).get('id') or 0

def _process_update(u):
    cb = u.get('callback_query')
    try:
        if cb:
            if not _handle_callback(cb): _core_callback(cb)
        elif 'message' in u:
            m = u['message']
            if not _handle_message(m): _core_message(m)
        elif 'chat_member' in u:
            _on_chat_member(u['chat_member'])
    except Exception as e:
        print(f"{spy28}[!] update error: {e}{reset}")
        if cb: answer_callback(cb.get('id'), 'Something went wrong, please try again.', True)

def dispatch(u):
    """Hand one update to the worker for its user. Returns immediately."""
    cb = u.get('callback_query')
    if cb and cb.get('id') and not (cb.get('data') or '').startswith(_NO_PREANSWER):
        _ANS_POOL.submit(answer_callback, cb['id'])        # stops the button's loading spinner right now
    _LANE_POOLS[_update_key(u) % LANES].submit(_process_update, u)

def run_bot():
    offset = None
    while True:
        for u in _poll(offset):
            offset = u['update_id'] + 1
            dispatch(u)

# ─────────────────────────── Render: health port + keep-alive ──────────────
# ─────────────────────────── public API (Premium Unlimited) ────────────────
# A Premium Unlimited user makes a personal key in the bot and sends mail checks from their own script.
# API checks are counted in their own tables (api_usage / check_log.src='api') and never touch the daily
# limit or the bonus balance. Keys are stored only as SHA-256 hashes; the full key is shown once.
import math
import hashlib as _hashlib
from urllib.parse import parse_qs as _parse_qs

def _envf(name, default):
    try: return float(os.getenv(name, '').strip() or default)
    except ValueError: return float(default)

API_RATE = _envf('API_RATE', 5)                          # emails per second, per key (0 = no limit)
API_BATCH_MAX = max(1, _env_int('API_BATCH_MAX', 50))    # emails per request
API_BURST = max(_env_int('API_BURST', 25), API_BATCH_MAX)
API_WORKERS = max(1, _env_int('API_WORKERS', 8))         # checks running at once, all keys together
PUBLIC_URL = (os.getenv('PUBLIC_URL') or os.getenv('RENDER_EXTERNAL_URL') or '').strip().rstrip('/')
_API_POOL = ThreadPoolExecutor(API_WORKERS)
_API_SEM = threading.BoundedSemaphore(max(1, _env_int('API_MAX_INFLIGHT', 24)))
_API_BUCKETS, _api_bl = {}, threading.Lock()
_API_MAP = {'taken': 'taken', 'not_taken': 'available', 'unknown': 'unknown'}

def api_allowed(uid):
    """Premium Unlimited (and admins). Checked on every request, so an expired plan stops working at once."""
    return user_limit(uid) is None

def _khash(key): return _hashlib.sha256(key.encode()).hexdigest()

def api_key_info(uid):
    with db() as con: return con.execute("SELECT * FROM api_keys WHERE user_id=? AND active=1", (uid,)).fetchone()

def api_key_create(uid):
    """New key (replaces any old one). Returns the full key: this is the only time it can be shown."""
    key = 'ek_' + _secrets.token_hex(20)
    with db() as con:
        con.execute("INSERT OR REPLACE INTO api_keys(user_id,key_hash,prefix,created_at,last_used,active) VALUES(?,?,?,?,NULL,1)",
                    (uid, _khash(key), key[:11], _now()))
    return key

def api_key_revoke(uid):
    with db() as con: return con.execute("UPDATE api_keys SET active=0 WHERE user_id=?", (uid,)).rowcount

def api_auth(key):
    """-> (user_id, None) or (None, (http_status, error_code, message))"""
    key = (key or '').strip()
    bad = (401, 'invalid_api_key', 'Missing or invalid API key. Send it in the X-API-Key header.')
    if not key.startswith('ek_') or len(key) > 80: return None, bad
    with db() as con: r = con.execute("SELECT user_id FROM api_keys WHERE key_hash=? AND active=1", (_khash(key),)).fetchone()
    if not r: return None, bad
    uid = r['user_id']
    if is_banned(uid) and not is_admin(uid): return None, (403, 'account_disabled', 'This account has been disabled.')
    if not api_allowed(uid): return None, (403, 'premium_required', 'API access needs an active Premium Unlimited plan.')
    return uid, None

def _api_take(uid, n):
    """Token bucket per key. -> 0 when allowed, otherwise the seconds to wait."""
    if API_RATE <= 0 or n <= 0: return 0
    now = time.time()
    with _api_bl:
        tok, ts = _API_BUCKETS.get(uid, (float(API_BURST), now))
        tok = min(float(API_BURST), tok + (now - ts) * API_RATE)
        if tok >= n:
            _API_BUCKETS[uid] = (tok - n, now); return 0
        _API_BUCKETS[uid] = (tok, now)
        return (n - tok) / API_RATE

def _api_norm(e):
    e = str(e or '').strip().lower()
    return e + '@' + SUPPORTED_DOMAINS[0] if e and '@' not in e else e      # a bare name means @hi2.in, like the bot

def api_stats(uid):
    with db() as con:
        t = con.execute("SELECT COALESCE(SUM(requests),0) r, COALESCE(SUM(ok),0) o, COALESCE(SUM(unknown),0) u "
                        "FROM api_usage WHERE user_id=?", (uid,)).fetchone()
        d = con.execute("SELECT requests r, ok o, unknown u FROM api_usage WHERE user_id=? AND day=?", (uid, _today())).fetchone()
    return {'today': {'requests': d['r'] if d else 0, 'checked': d['o'] if d else 0, 'unknown': d['u'] if d else 0},
            'total': {'requests': t['r'], 'checked': t['o'], 'unknown': t['u']}}

def api_run(uid, raw):
    """Check a list of addresses for an authenticated user. -> (http_status, json_body)"""
    items, seen = [], set()
    for e in raw:
        e = _api_norm(e)
        if e and e not in seen: seen.add(e); items.append(e)
    if not items:
        return 400, {'ok': False, 'error': 'no_email', 'message': "Send 'email' or 'emails'."}
    if len(items) > API_BATCH_MAX:
        return 400, {'ok': False, 'error': 'too_many', 'message': f'At most {API_BATCH_MAX} emails per request.'}
    valid = [e for e in items if engine.valid_email(e)]
    wait = _api_take(uid, len(valid))
    if wait:
        return 429, {'ok': False, 'error': 'rate_limited', 'retry_after': max(1, math.ceil(wait)),
                     'message': f'Slow down: about {API_RATE:g} emails per second are allowed.'}
    futs = {e: _API_POOL.submit(check_hi2_email, e) for e in valid}
    res = {}
    for e, f in futs.items():
        try: res[e] = f.result(timeout=100)
        except Exception: res[e] = 'unknown'
    results = [{'email': e, 'status': _API_MAP.get(res[e], 'unknown') if e in res else 'invalid'} for e in items]
    summary = {k: sum(1 for r in results if r['status'] == k) for k in ('taken', 'available', 'unknown', 'invalid')}
    answered = summary['taken'] + summary['available']
    try:                                    # one transaction: the log rows, the API counters and the key's last-used time
        with db() as con:
            con.executemany("INSERT INTO check_log(user_id,email,result,ts,src) VALUES(?,?,?,?,'api')",
                            [(uid, e, res[e], _now()) for e in valid])
            con.execute("INSERT INTO api_usage(user_id,day,requests,ok,unknown) VALUES(?,?,1,?,?) "
                        "ON CONFLICT(user_id,day) DO UPDATE SET requests=requests+1, ok=ok+excluded.ok, unknown=unknown+excluded.unknown",
                        (uid, _today(), answered, summary['unknown']))
            con.execute("UPDATE api_keys SET last_used=? WHERE user_id=?", (_now(), uid))
    except Exception as e:
        print(f"{spy28}[!] api log: {e}{reset}")
    body = {'ok': True, 'count': len(results), 'results': results, 'summary': summary}
    if len(results) == 1: body.update(email=results[0]['email'], status=results[0]['status'])
    return 200, body

def api_me(uid):
    k = api_key_info(uid); st = api_stats(uid); key, exp = plan_info(uid)
    return {'ok': True, 'plan': PLANS[key]['name'] if key else ('Admin' if is_admin(uid) else 'Free'),
            'plan_expires': _fmt(exp) if key else None, 'key_prefix': k['prefix'] if k else None, 'usage': st,
            'limits': {'emails_per_second': API_RATE, 'max_emails_per_request': API_BATCH_MAX}}

# ── the bot screens for the API ──
def _api_snippets(key='YOUR_KEY'):
    base = PUBLIC_URL or 'https://YOUR-BOT-URL'
    return ("<pre>curl -X POST " + esc(base) + "/api/v1/check \\\n"
            f"  -H \"X-API-Key: {esc(key)}\" \\\n"
            "  -H \"Content-Type: application/json\" \\\n"
            "  -d '{\"emails\": [\"john@hi2.in\", \"jane\"]}'</pre>")

def api_screen(uid):
    """-> (text, keyboard)"""
    if not api_allowed(uid):
        return "\n".join([bq(f"{E('link')} {sc('API access')}"), "",
            row('lock', 'Needs', sc('Premium Unlimited')), SEP,
            f"{E('bolt')} {sc('Check mails from your own script with a personal API key.')}",
            f"{E('pin')} {sc('API checks are counted separately and never use your daily checks.')}"]), \
            back_kb([btn('Buy Premium', 'pay', style='primary', callback_data='buy')])
    k = api_key_info(uid); st = api_stats(uid)
    lines = [bq(f"{E('link')} {sc('API access')}"), "",
             row('link', 'Endpoint', f"<code>{esc(PUBLIC_URL or '(PUBLIC_URL is not set)')}/api/v1/check</code>")]
    if not k:
        lines += [SEP, f"{E('pin')} {sc('Create a key to start. It is shown once, so copy it right away.')}"]
        return "\n".join(lines), back_kb([btn('Create API Key', 'ok', style='success', callback_data='apik_new')])
    lines += [row('lock', 'Your Key', f"<code>{esc(k['prefix'])}…</code>"),
              row('calendar', 'Last Used', _fmt(k['last_used']) if k['last_used'] else sc('Never')), SEP,
              f"{E('stats')} <b>{sc('API checks (separate from the bot)')}</b>",
              row('mail', 'Today', f"{st['today']['checked']} · {st['today']['requests']} {sc('requests')}"),
              row('box', 'Total', f"{st['total']['checked']} · {st['total']['requests']} {sc('requests')}"),
              row('bolt', 'Speed', f"{API_RATE:g} {sc('emails / second')} · {sc('max')} {API_BATCH_MAX} {sc('per request')}"), SEP,
              f"{E('pin')} {sc('Unknown answers are not counted as checks.')}"]
    return "\n".join(lines), back_kb(
        [btn('How To Use', 'pin', callback_data='apik_help')],
        [btn('New Key', 'lock', callback_data='apik_c:regen'), btn('Revoke', 'ban', style='danger', callback_data='apik_c:rev')])

def api_new_key_text(key):
    return "\n".join([bq(f"{E('ok')} {sc('Your API key')}"), "",
        f"<code>{esc(key)}</code>", "",
        f"{E('warn')} {sc('Copy it now. It is shown only once and cannot be recovered; make a new key if you lose it.')}",
        "", _api_snippets(key)])

def api_help_text():
    base = PUBLIC_URL or 'https://YOUR-BOT-URL'
    return "\n".join([bq(f"{E('pin')} {sc('API quick start')}"), "",
        row('link', 'Check', f"<code>POST {esc(base)}/api/v1/check</code>"),
        row('stats', 'Usage', f"<code>GET {esc(base)}/api/v1/me</code>"),
        row('lock', 'Header', "<code>X-API-Key: your key</code>"), SEP, _api_snippets(),
        "", f"{E('bolt')} {sc('Answers: taken, available, unknown, invalid.')}",
        f"{E('pin')} {sc('A name without @ means @hi2.in. The ready-made python script is in the README.')}"])

# ─────────────────────────── Render: health port + keep-alive ──────────────
class _Health(BaseHTTPRequestHandler):
    """Health check for Render ('/') and the public API ('/api/v1/...')."""
    def _json(self, code, obj, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items(): self.send_header(k, str(v))
        self.end_headers(); self.wfile.write(body)

    def _err(self, code, error, message, extra=None):
        self._json(code, {'ok': False, 'error': error, 'message': message}, extra)

    def _key(self):
        k = self.headers.get('X-API-Key') or ''
        a = self.headers.get('Authorization') or ''
        if not k and a.lower().startswith('bearer '): k = a[7:]
        return k.strip()

    def _api(self, method):
        path, _q, qs = self.path.partition('?'); path = path.rstrip('/')
        if path == '/api/v1/health': return self._json(200, {'ok': True})
        if path not in ('/api/v1/check', '/api/v1/me'): return self._err(404, 'not_found', 'Unknown endpoint.')
        if path == '/api/v1/me' and method != 'GET':
            return self._err(405, 'method_not_allowed', 'Use GET for /api/v1/me.')
        uid, err = api_auth(self._key())
        if err: return self._err(*err)
        if path == '/api/v1/me': return self._json(200, api_me(uid))
        raw = []
        if method == 'POST':
            try:
                n = int(self.headers.get('Content-Length', '0'))
                if n <= 0 or n > 65536: return self._err(400, 'bad_body', 'Send a JSON body up to 64 KB.')
                data = json.loads(self.rfile.read(n).decode('utf-8'))
                if not isinstance(data, dict): raise ValueError
            except Exception:
                return self._err(400, 'bad_json', 'The body must be a JSON object.')
            e1, es = data.get('email'), data.get('emails')
            if isinstance(e1, str): raw.append(e1)
            if isinstance(es, list): raw += [x for x in es if isinstance(x, str)]
        else:
            q = _parse_qs(qs)
            raw += q.get('email', [])
            for s in q.get('emails', []): raw += [x for x in s.split(',') if x.strip()]
        if not _API_SEM.acquire(blocking=False):
            return self._err(503, 'busy', 'The server is busy. Retry in a moment.', {'Retry-After': 2})
        try:
            code, body = api_run(uid, raw)
        finally:
            _API_SEM.release()
        self._json(code, body, {'Retry-After': body['retry_after']} if code == 429 else None)

    def do_GET(self):
        if self.path.startswith('/api/'): return self._api('GET')
        body = b"ok"
        self.send_response(200); self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        if self.path.startswith('/api/'): return self._api('POST')
        self._err(404, 'not_found', 'Unknown endpoint.')

    def do_HEAD(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
    def log_message(self, *a): pass

def start_health_server():
    port = _env_int("PORT", 10000)
    srv = ThreadingHTTPServer(("0.0.0.0", port), _Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"{spy28}health server on :{port}{reset}")

def _keepalive():
    url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if not url: return
    while True:
        time.sleep(600)
        try: requests.get(url, timeout=15)
        except Exception: pass

def main():
    if not BOT_TOKEN:
        sys.exit("BOT_TOKEN is not set.")
    init_db()
    start_health_server()
    threading.Thread(target=_keepalive, daemon=True).start()
    print(f"{spy28}start-up restore: {restore_from_pinned()}{reset}")     # pinned backup first, before anyone is served
    if LOG_CHANNEL:
        threading.Thread(target=_log_worker, daemon=True).start()
        threading.Thread(target=_backup_worker, daemon=True).start()
    else:
        print(f"{spy28}[!] LOG_CHANNEL not set - channel logging and automatic backups are OFF{reset}")
    if not OWNER_ID:
        print(f"{spy28}[!] OWNER_ID not set - admin panel and payment approval are disabled{reset}")
    if not UPI_ID:
        print(f"{spy28}[!] UPI_ID not set - the Buy Premium flow will say payments are unavailable{reset}")
    if qrcode is None:
        print(f"{spy28}[!] qrcode missing - users will only see the UPI id{reset}")
    print(f"{spy28}checker back-end: {engine.MODE_NAME}{reset}")
    _call('deleteWebhook')
    def _fs_startup():                       # tell the owner right away if force-join cannot be verified
        time.sleep(5)
        try:
            rep = fs_diag()
            if OWNER_ID and '❌' in rep: send_message(OWNER_ID, rep)
        except Exception as e: print(f"{spy28}[!] force-join check: {e}{reset}")
    threading.Thread(target=_fs_startup, daemon=True).start()
    _call('setMyCommands', {'commands': json.dumps([
        {'command': 'start', 'description': 'Main menu'},
        {'command': 'premium', 'description': 'Buy premium'},
        {'command': 'cancel', 'description': 'Cancel the current step'}])})
    print(f"{spy28}bot is running{reset}")
    run_bot()

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass