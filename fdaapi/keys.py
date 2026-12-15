"""Local API-key + rate-limit scaffolding. Keys live in data/keys.db (sha256 hashes only). No billing integration.
CLI: python3 -m fdaapi.keys create --tier free|pro|bulk [--label TEXT]    |    python3 -m fdaapi.keys list
"""
import hashlib, secrets, sqlite3, sys, threading, time
from datetime import datetime, timezone
from pathlib import Path

import os
KEYS_DB = Path(os.environ.get("KEYS_DB") or Path(__file__).resolve().parent.parent / "data" / "keys.db")
# Monthly call quotas. free/pro come from the plan; bulk quota is a placeholder until pricing is set.
TIERS = {
    "anon": {"monthly": None, "daily": 30, "per_minute": 10, "label": "No key (trial, per IP)"},
    "free": {"monthly": 100, "daily": None, "per_minute": 30, "label": "Free: 100 calls/mo"},
    "pro": {"monthly": 5000, "daily": None, "per_minute": 120, "label": "Pro: 5,000 calls/mo (paid plans coming)"},
    "bulk": {"monthly": 25000, "daily": None, "per_minute": 300, "label": "Bulk: 25,000 calls/mo + CSV export (paid plans coming; quota is a placeholder)"},
}
_lock = threading.Lock()
_minute = {}


def _db():
    KEYS_DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(KEYS_DB, check_same_thread=False)
    c.executescript("CREATE TABLE IF NOT EXISTS api_keys (key_hash TEXT PRIMARY KEY, prefix TEXT, tier TEXT, label TEXT, created_at TEXT, active INTEGER DEFAULT 1);"
                    "CREATE TABLE IF NOT EXISTS usage (subject TEXT, period TEXT, calls INTEGER, PRIMARY KEY (subject, period));")
    return c


def h(k):
    return hashlib.sha256(k.encode()).hexdigest()


def create(tier, label=""):
    if tier not in ("free", "pro", "bulk"):
        raise ValueError("tier must be free, pro or bulk")
    k = "fdi_" + secrets.token_urlsafe(24)
    c = _db()
    c.execute("INSERT INTO api_keys VALUES (?,?,?,?,?,1)", (h(k), k[:10], tier, label, datetime.now(timezone.utc).isoformat()))
    c.commit(); c.close()
    return k


def lookup(k):
    c = _db()
    r = c.execute("SELECT tier, active FROM api_keys WHERE key_hash=?", (h(k),)).fetchone()
    c.close()
    return r[0] if r and r[1] else None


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
        print(create(tier, label))
    elif a[:1] == ["list"]:
        for r in _db().execute("SELECT prefix, tier, label, created_at, active FROM api_keys"):
            print(r)
    else:
        print(__doc__)
