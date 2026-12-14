import os
import re
import smtplib
import socket
import ssl
import threading
import time

import requests
from dotenv import load_dotenv
try:
    import dns.resolver
    HAVE_DNS = True
except ImportError:
    HAVE_DNS = False


def _f(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)

load_dotenv()
SUPPORTED_DOMAINS = ("hi2.in", "telegmail.com")

SMTP_FALLBACK_MX = os.getenv("SMTP_FALLBACK_MX", "mx.checker.in")
SMTP_HELO = os.getenv("SMTP_HELO", "mx.google.com")
SMTP_SENDER = os.getenv("SMTP_SENDER", "postmaster@gmail.com")
SMTP_TIMEOUT = _f("SMTP_TIMEOUT", 15)
SMTP_RETRIES = int(_f("SMTP_RETRIES", 2))
SMTP_RATE = _f("SMTP_RATE", 6)                       # RCPTs / second, all threads together
SMTP_MAX_PER_CONN = int(_f("SMTP_MAX_PER_CONN", 250))
SESSION_IDLE = 25                                    # seconds before an idle session is re-opened
MX_TTL = 3600

_TLS_CTX = ssl.create_default_context()
_TLS_CTX.check_hostname = False      # MX hostnames rarely match their certificates
_TLS_CTX.verify_mode = ssl.CERT_NONE

CHECKER_URL = os.getenv("CHECKER_URL", "").strip().rstrip("/")
CHECKER_KEY = os.getenv("CHECKER_KEY", "").strip()
MODE_NAME = "remote" if CHECKER_URL else "local smtp"

# fullmatch() is used everywhere: nothing with whitespace / CR / LF can reach the SMTP socket
EMAIL_RE = re.compile(r"[a-z0-9][a-z0-9._%+\-]{0,63}@(?:hi2\.in|telegmail\.com)")


def valid_email(e):
    return bool(e) and bool(EMAIL_RE.fullmatch(e))


FREE_SIGNALS = (
    "does not exist", "does not exists", "not exist",
    "deleted his telegram", "deleted their telegram",
    "no such user", "unknown user",
)
TAKEN_SIGNALS = (
    "blocked by the fakemail user", "blocked by user", "address blocked",
    "already exists", "already taken", "mailbox exists",
)
THROTTLE_SIGNALS = (
    "too many", "rate limit", "ratelimit", "throttl", "slow down",
    "try again", "greylist", "temporarily",
)
THROTTLE_CODES = {421, 450, 451, 452}

STATS = {"ok": 0, "fail": 0, "last_err": ""}


def classify(code, text):
    t = (text or "").lower()
    for sig in FREE_SIGNALS:
        if sig in t:
            return "AVAILABLE", f"{code} free: {text[:90]}"
    for sig in TAKEN_SIGNALS:
        if sig in t:
            return "TAKEN", f"{code} exists: {text[:90]}"
    if code == 250:
        return "TAKEN", "250 accepted (mailbox exists)"
    if code in THROTTLE_CODES or any(s in t for s in THROTTLE_SIGNALS):
        return "THROTTLE", f"{code} throttle: {text[:90]}"
    if code in (550, 551, 552, 553, 554):
        return "TAKEN", f"{code} rejected: {text[:90]}"
    return "UNKNOWN", f"unexpected {code}: {text[:90]}"


# ───────────────────────── MX lookup ─────────────────────────
_mx_cache, _mx_lock = {}, threading.Lock()


def resolve_mx(domain):
    now = time.time()
    with _mx_lock:
        hit = _mx_cache.get(domain)
        if hit and hit[1] > now:
            return hit[0]
    mx = None
    if HAVE_DNS:
        try:
            res = dns.resolver.Resolver(configure=True)
            res.timeout, res.lifetime = 4, 4
            ans = sorted(res.resolve(domain, "MX"), key=lambda r: r.preference)
            mx = str(ans[0].exchange).rstrip(".") if ans else None
        except Exception:
            mx = None
    mx = mx or SMTP_FALLBACK_MX
    with _mx_lock:
        _mx_cache[domain] = (mx, now + MX_TTL)
    return mx


# ───────────────────────── pacing ─────────────────────────
class _Pacer:
    """Global token bucket + adaptive back-off shared by every worker thread."""

    def __init__(self, per_sec):
        self.interval = 1.0 / per_sec if per_sec > 0 else 0.0
        self.lock = threading.Lock()
        self.next_slot = time.time()
        self.pause_until = 0.0
        self.strikes = 0

    def wait(self):
        with self.lock:
            pause = self.pause_until - time.time()
        if pause > 0:
            time.sleep(min(pause, 60))
        if not self.interval:
            return
        with self.lock:
            slot = max(time.time(), self.next_slot)
            self.next_slot = slot + self.interval
        delay = slot - time.time()
        if delay > 0:
            time.sleep(delay)

    def penalise(self):
        with self.lock:
            self.strikes = min(self.strikes + 1, 6)
            back = min(2 ** self.strikes, 60)
            self.pause_until = max(self.pause_until, time.time() + back)
        return back

    def reward(self):
        with self.lock:
            if self.strikes:
                self.strikes -= 1


_PACER = _Pacer(SMTP_RATE)


# ───────────────────────── SMTP session ─────────────────────────
class _Session:
    """One reusable SMTP session: connect once, many RCPTs."""

    def __init__(self, mx):
        self.mx = mx
        self.smtp = None
        self.budget = SMTP_MAX_PER_CONN
        self.in_txn = False
        self.last_used = 0.0

    def open(self):
        self.close()
        s = smtplib.SMTP(timeout=SMTP_TIMEOUT)
        s.connect(self.mx, 25)
        s._host = self.mx          # older Pythons leave this empty -> starttls() raises ValueError
        s.ehlo(SMTP_HELO)
        if s.has_extn("starttls"):
            try:
                s.starttls(context=_TLS_CTX)
                s.ehlo(SMTP_HELO)
            except (ssl.SSLError, ValueError, smtplib.SMTPException):
                # server refused / broke TLS: carry on in plain text (only a RCPT probe, nothing sensitive)
                s.close()
                s = smtplib.SMTP(timeout=SMTP_TIMEOUT)
                s.connect(self.mx, 25)
                s._host = self.mx
                s.ehlo(SMTP_HELO)
        self.smtp = s
        self.in_txn = False
        self.budget = SMTP_MAX_PER_CONN
        self.last_used = time.time()

    def close(self):
        if self.smtp:
            try:
                self.smtp.docmd("QUIT")
                self.smtp.close()
            except Exception:
                pass
        self.smtp = None
        self.in_txn = False

    def rcpt(self, email):
        if self.smtp is None or time.time() - self.last_used > SESSION_IDLE:
            self.open()
        if not self.in_txn:
            code, txt = self.smtp.mail(SMTP_SENDER)
            if code // 100 != 2:
                raise smtplib.SMTPSenderRefused(code, txt, SMTP_SENDER)
            self.in_txn = True
        code, txt = self.smtp.docmd("RCPT", f"TO:<{email}>")
        text = txt.decode(errors="ignore") if isinstance(txt, bytes) else str(txt or "")
        self.last_used = time.time()
        # Accepted recipients pile up inside one transaction (servers cap that) -> reset after each one
        if code // 100 == 2 or code in (421, 452, 503):
            try:
                self.smtp.docmd("RSET")
            except Exception:
                pass
            self.in_txn = False
        self.budget -= 1
        if self.budget <= 0:
            self.close()
        return code, text


_tls = threading.local()


def _local_check(email):
    domain = email.split("@", 1)[1]
    sessions = getattr(_tls, "sessions", None)
    if sessions is None:
        sessions = _tls.sessions = {}
    status = "UNKNOWN"
    for attempt in range(SMTP_RETRIES + 1):
        _PACER.wait()
        sess = sessions.get(domain)
        if sess is None:
            sess = sessions[domain] = _Session(resolve_mx(domain))
        try:
            code, text = sess.rcpt(email)
            status, _detail = classify(code, text)
        except (smtplib.SMTPException, socket.timeout, OSError, ValueError) as e:
            status = "UNKNOWN"
            STATS["last_err"] = f"{type(e).__name__}: {e}"[:160]
            sess.close()
            sessions.pop(domain, None)
        if status == "THROTTLE":
            _PACER.penalise()
            continue
        if status != "UNKNOWN":
            _PACER.reward()
            break
        if attempt < SMTP_RETRIES:
            time.sleep(1.0 + attempt)
    return {"TAKEN": "taken", "AVAILABLE": "not_taken"}.get(status, "unknown")


def _remote_check(email):
    try:
        r = requests.post(CHECKER_URL + "/check", json={"email": email},
                          headers={"X-API-Key": CHECKER_KEY}, timeout=90)
        if r.ok:
            v = (r.json() or {}).get("result")
            return v if v in ("taken", "not_taken") else "unknown"
        STATS["last_err"] = f"remote HTTP {r.status_code}"
    except Exception as e:
        STATS["last_err"] = f"remote {type(e).__name__}"
    return "unknown"


def check_hi2_email(email):
    """-> 'taken' | 'not_taken' | 'unknown'  (never raises)"""
    email = (email or "").strip().lower()
    if not valid_email(email):
        return "unknown"
    try:
        res = _remote_check(email) if CHECKER_URL else _local_check(email)
    except Exception as e:
        STATS["last_err"] = f"{type(e).__name__}: {e}"[:160]
        res = "unknown"
    STATS["ok" if res != "unknown" else "fail"] += 1
    return res


def diagnose():
    """-> [(ok, label, detail)] for the admin /smtp command."""
    out = []
    if CHECKER_URL:
        t0 = time.time()
        try:
            r = requests.get(CHECKER_URL + "/health", timeout=10)
            out.append((r.ok, "remote checker", f"HTTP {r.status_code} · {int((time.time() - t0) * 1000)} ms"))
        except Exception as e:
            out.append((False, "remote checker", type(e).__name__))
        return out
    for d in SUPPORTED_DOMAINS:
        mx = resolve_mx(d)
        t0 = time.time()
        try:
            s = smtplib.SMTP(timeout=8)
            s.connect(mx, 25)
            s._host = mx
            try:
                s.quit()
            except Exception:
                pass
            out.append((True, d, f"{mx} · {int((time.time() - t0) * 1000)} ms"))
        except Exception as e:
            out.append((False, d, f"{mx} · {type(e).__name__}"))
    return out