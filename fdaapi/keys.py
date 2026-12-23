"""API keys + rate limits. Keys live in data/keys.db (sha256 hashes only; the email given at signup is stored beside the hash).
Plans (approved 2026-12-14): Free 1,000 calls/mo, Pro $29/mo 10,000, Team $79/mo 50,000 + CSV export (internal tier name "bulk").
CLI: python3 -m fdaapi.keys create --tier free|pro|bulk [--label TEXT] [--email ADDRESS]    |    python3 -m fdaapi.keys list
Operator-only complimentary Pro trial (no HTTP route; run on the machine that holds KEYS_DB):
     python3 -m fdaapi.keys trial --email ADDRESS [--days 14] [--label TEXT]   issue a Pro key that drops back to Free after --days
     python3 -m fdaapi.keys expire-trials                                     downgrade every trial whose end date has passed (also done lazily on use)
     python3 -m fdaapi.keys trials                                            list trial keys (prefix, email, tier, end date, active) - never the key itself
"""
import hashlib, re, secrets, sqlite3, sys, threading, time
from datetime import datetime, timezone
from pathlib import Path

import os
KEYS_DB = Path(os.environ.get("KEYS_DB") or Path(__file__).resolve().parent.parent / "data" / "keys.db")
# Monthly call quotas, counted per UTC calendar month. Anonymous callers get a daily per-IP trial instead.
TIERS = {
    "anon": {"monthly": None, "daily": 30, "per_minute": 10, "label": "No key (trial, per IP): 30 calls/day"},
    "free": {"monthly": 1000, "daily": None, "per_minute": 30, "label": "Free: 1,000 calls/mo, 30/min"},
    "pro": {"monthly": 10000, "daily": None, "per_minute": 120, "label": "Pro, $29/mo: 10,000 calls/mo, 120/min, commercial use"},
    "bulk": {"monthly": 50000, "daily": None, "per_minute": 300, "label": "Team, $79/mo: 50,000 calls/mo, 300/min, CSV export"},
}
FREE_KEYS_PER_IP_PER_DAY = 3      # keys issued per IP per UTC day
SIGNUP_ATTEMPTS_PER_IP_PER_DAY = 20   # any signup request that passes validation, so the form can't be used to probe emails
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[a-z]{2,}")
_lock = threading.Lock()
_minute = {}


def _db():
    KEYS_DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(KEYS_DB, check_same_thread=False)
    c.executescript("CREATE TABLE IF NOT EXISTS api_keys (key_hash TEXT PRIMARY KEY, prefix TEXT, tier TEXT, label TEXT, created_at TEXT, active INTEGER DEFAULT 1, email TEXT);"
                    "CREATE TABLE IF NOT EXISTS usage (subject TEXT, period TEXT, calls INTEGER, PRIMARY KEY (subject, period));")
    cols = [r[1] for r in c.execute("PRAGMA table_info(api_keys)")]
    if "email" not in cols:   # databases created before self-serve signup
        c.execute("ALTER TABLE api_keys ADD COLUMN email TEXT")
    if "trial_expires_at" not in cols:   # complimentary Pro trials (operator-issued); NULL for every other key
        c.execute("ALTER TABLE api_keys ADD COLUMN trial_expires_at TEXT")
    # one ACTIVE free key per email address (enforced by the database, not only by the check in signup_free)
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_free_email ON api_keys(email) WHERE tier='free' AND active=1 AND email IS NOT NULL")
    c.commit()
    return c


def h(k):
    return hashlib.sha256(k.encode()).hexdigest()


def create(tier, label="", email=None):
    if tier not in ("free", "pro", "bulk"):
        raise ValueError("tier must be free, pro or bulk")
    k = "fdi_" + secrets.token_urlsafe(24)
    c = _db()
    try:
        c.execute("INSERT INTO api_keys (key_hash, prefix, tier, label, created_at, active, email) VALUES (?,?,?,?,?,1,?)",
                  (h(k), k[:10], tier, label, datetime.now(timezone.utc).isoformat(), (email or "").strip().lower() or None))
        c.commit()
    finally:
        c.close()    # also releases the write lock if the insert was refused (for example a duplicate free key for one email)
    return k


def _bump(c, subject, period, limit):
    """Increment a counter and return True if still within limit. Caller holds _lock."""
    r = c.execute("SELECT calls FROM usage WHERE subject=? AND period=?", (subject, period)).fetchone()
    if r and r[0] >= limit:
        return False
    c.execute("INSERT INTO usage VALUES (?,?,1) ON CONFLICT(subject, period) DO UPDATE SET calls = calls + 1", (subject, period))
    return True


def signup_free(email, ip, now=None):
    """Self-serve free key. Returns (status, key_or_None). status: ok | bad_email | exists | ip_limit.
    Rules: one active free key per email address; at most FREE_KEYS_PER_IP_PER_DAY keys per IP per UTC day.
    The raw key is returned once and never stored; only its hash and the email are."""
    email = (email or "").strip().lower()
    if len(email) > 200 or not EMAIL_RE.fullmatch(email):
        return "bad_email", None
    day = datetime.fromtimestamp(now or time.time(), timezone.utc).strftime("%Y-%m-%d")
    ip = ip or "?"
    with _lock:
        c = _db()
        try:
            if not _bump(c, "signup-try:" + ip, day, SIGNUP_ATTEMPTS_PER_IP_PER_DAY):
                c.commit(); return "ip_limit", None
            if c.execute("SELECT 1 FROM api_keys WHERE email=? AND tier='free' AND active=1", (email,)).fetchone():
                c.commit(); return "exists", None
            if not _bump(c, "signup-key:" + ip, day, FREE_KEYS_PER_IP_PER_DAY):
                c.commit(); return "ip_limit", None
            k = "fdi_" + secrets.token_urlsafe(24)
            try:
                c.execute("INSERT INTO api_keys (key_hash, prefix, tier, label, created_at, active, email) VALUES (?,?,?,?,?,1,?)",
                          (h(k), k[:10], "free", "self-serve", datetime.now(timezone.utc).isoformat(), email))
            except sqlite3.IntegrityError:
                c.rollback(); return "exists", None
            c.commit()
            return "ok", k
        finally:
            c.close()


# ---- complimentary Pro trials (operator only) -------------------------------------------------------------------------
TRIAL_DAYS = 14
TRIAL_MAX_DAYS = 90


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _downgrade_trial(c, key_hash):
    """Trial over: same outcome as a paid subscription ending. The key goes back to Free and keeps working; its webhooks and email alerts are
    paused. If the same email already holds another active free key (one per email), this key is switched off instead."""
    from . import webhooks, alerts   # lazy: both import keys
    webhooks.pause_for_key(c, key_hash)
    alerts.pause_for_key(c, key_hash)
    try:
        c.execute("UPDATE api_keys SET tier='free', active=1, trial_expires_at=NULL WHERE key_hash=?", (key_hash,))
        return "free"
    except sqlite3.IntegrityError:
        c.execute("UPDATE api_keys SET active=0, trial_expires_at=NULL WHERE key_hash=?", (key_hash,))
        return "off"


def create_trial(email=None, days=TRIAL_DAYS, label="", now=None):
    """Issue a complimentary Pro key that expires back to Free after days days. Returns (key, expires_at_iso).
    Operator only: there is no HTTP route for this, so nobody can mint Pro keys over the web."""
    days = int(days)
    if not 1 <= days <= TRIAL_MAX_DAYS:
        raise ValueError("days must be between 1 and %d" % TRIAL_MAX_DAYS)
    email = (email or "").strip().lower() or None
    if email and (len(email) > 200 or not EMAIL_RE.fullmatch(email)):
        raise ValueError("email does not look like an email address")
    now = now or time.time()
    expires = _iso(now + days * 86400)
    k = "fdi_" + secrets.token_urlsafe(24)
    c = _db()
    try:
        c.execute("INSERT INTO api_keys (key_hash, prefix, tier, label, created_at, active, email, trial_expires_at) VALUES (?,?,?,?,?,1,?,?)",
                  (h(k), k[:10], "pro", label or ("pro-trial-%dd" % days), _iso(now), email, expires))
        c.commit()
    finally:
        c.close()
    return k, expires


def expire_trials(now=None):
    """Downgrade every trial key whose end date has passed. Returns {"checked": n, "to_free": n, "switched_off": n}."""
    now_iso = _iso(now or time.time())
    out = {"checked": 0, "to_free": 0, "switched_off": 0}
    with _lock:
        c = _db()
        try:
            rows = c.execute("SELECT key_hash FROM api_keys WHERE trial_expires_at IS NOT NULL AND trial_expires_at<=? AND tier IN ('pro','bulk')", (now_iso,)).fetchall()
            for (kh,) in rows:
                out["checked"] += 1
                out["to_free" if _downgrade_trial(c, kh) == "free" else "switched_off"] += 1
            c.commit()
        finally:
            c.close()
    return out


def list_trials():
    """[(prefix, email, tier, trial_expires_at, active)] for keys issued as trials."""
    c = _db()
    rows = c.execute("SELECT prefix, email, tier, trial_expires_at, active FROM api_keys WHERE trial_expires_at IS NOT NULL OR label LIKE 'pro-trial-%' ORDER BY created_at").fetchall()
    c.close()
    return rows


def lookup(k):
    c = _db()
    try:
        r = c.execute("SELECT tier, active, trial_expires_at, key_hash FROM api_keys WHERE key_hash=?", (h(k),)).fetchone()
        if not r or not r[1]:
            return None
        if r[2] and r[0] in ("pro", "bulk") and r[2] <= _iso(time.time()):   # lazy expiry: a trial past its end date is Free from its next use
            _downgrade_trial(c, r[3])
            c.commit()
            r = c.execute("SELECT tier, active FROM api_keys WHERE key_hash=?", (h(k),)).fetchone()
            return r[0] if r and r[1] else None
        return r[0]
    finally:
        c.close()


def check(api_key, ip, cost=1, now=None):
    """Returns (allowed, info dict with tier/limit/remaining/reset or error)."""
    now = now or time.time()
    if api_key:
        tier = lookup(api_key)
        if not tier:
            return False, {"status": 401, "error": "Unknown or inactive API key."}
        subject = "key:" + h(api_key)[:16]
    else:
        tier, subject = "anon", "ip:" + (ip or "?")
    t = TIERS[tier]
    with _lock:
        win = int(now // 60)
        k = (subject, win)
        _minute[k] = _minute.get(k, 0) + cost
        if len(_minute) > 50000:
            _minute.clear()
        if _minute[k] > t["per_minute"]:
            return False, {"status": 429, "error": "Too many requests this minute (limit %d)." % t["per_minute"], "tier": tier, "retry_after": 60 - int(now % 60)}
        d = datetime.fromtimestamp(now, timezone.utc)
        if t["monthly"]:
            period, limit = d.strftime("%Y-%m"), t["monthly"]
            nm = datetime(d.year + (d.month == 12), d.month % 12 + 1, 1, tzinfo=timezone.utc)
        else:
            period, limit = d.strftime("%Y-%m-%d"), t["daily"]
            nm = datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() + 86400
            nm = datetime.fromtimestamp(nm, timezone.utc)
        c = _db()
        r = c.execute("SELECT calls FROM usage WHERE subject=? AND period=?", (subject, period)).fetchone()
        used = r[0] if r else 0
        if used + cost > limit:
            c.close()
            return False, {"status": 429, "error": "Quota used up for this period (%d calls). Upgrade or wait for reset." % limit, "tier": tier, "limit": limit, "remaining": 0, "reset": nm.isoformat()}
        c.execute("INSERT INTO usage VALUES (?,?,?) ON CONFLICT(subject, period) DO UPDATE SET calls = calls + ?", (subject, period, cost, cost))
        c.commit(); c.close()
    return True, {"tier": tier, "limit": limit, "remaining": limit - used - cost, "reset": nm.isoformat()}


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["create"]:
        tier = a[a.index("--tier") + 1] if "--tier" in a else "free"
        label = a[a.index("--label") + 1] if "--label" in a else ""
        email = a[a.index("--email") + 1] if "--email" in a else None
        print(create(tier, label, email))
    elif a[:1] == ["list"]:
        for r in _db().execute("SELECT prefix, tier, label, email, created_at, active, trial_expires_at FROM api_keys"):
            print(r)
    elif a[:1] == ["trial"]:
        import json
        email = a[a.index("--email") + 1] if "--email" in a else None
        days = a[a.index("--days") + 1] if "--days" in a else TRIAL_DAYS
        label = a[a.index("--label") + 1] if "--label" in a else ""
        k, exp = create_trial(email, days, label)
        print(json.dumps({"api_key": k, "tier": "pro", "trial_expires_at": exp, "after_expiry": "free"}))
    elif a[:1] == ["expire-trials"]:
        import json
        print(json.dumps(expire_trials()))
    elif a[:1] == ["trials"]:
        for r in list_trials():
            print(r)
    else:
        print(__doc__)
