"""Stripe billing, OFF by default. Stdlib only (no Stripe SDK): signature check by hand, Stripe REST calls through urllib.
Enable with BILLING_ENABLED=1 plus the secrets below. With the flag off every billing route returns 404 and nothing here touches the database.

Env (set with `flyctl secrets set`; none are in the repo):
  STRIPE_SECRET_KEY        sk_test_... first, sk_live_... only after Caden approves go-live
  STRIPE_WEBHOOK_SECRET    whsec_... from the webhook endpoint in the Stripe Dashboard
  STRIPE_PRICE_PRO, STRIPE_PRICE_TEAM                  price_... ids of the MONTHLY prices (required for the plans page and checkout)
  STRIPE_PRICE_PRO_MONTH, STRIPE_PRICE_TEAM_MONTH      same thing under the older names (either spelling works)
  STRIPE_PRICE_PRO_YEAR, STRIPE_PRICE_TEAM_YEAR        OPTIONAL yearly price ids. Not offered on the plans page; only used if set (API checkout and tier mapping)
  SITE_URL                 https://labelclerk.com (success/cancel/portal return URLs)
Tier names inside keys.py: Pro = "pro", Team = "bulk".
Tables live in the same SQLite file as the API keys (KEYS_DB, on the Fly volume).
"""
import hashlib, hmac, json, os, sqlite3, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from . import keys, webhooks, alerts

API = "https://api.stripe.com/v1"
TOLERANCE = 300            # seconds a signed timestamp may differ from now (replay window)
REVEAL_TTL = 24 * 3600     # how long a freshly issued key waits on the success page
LIVE_STATUSES = {"active", "trialing", "past_due"}   # past_due keeps access while Stripe retries the card
DEAD_STATUSES = {"canceled", "unpaid", "incomplete_expired", "paused"}


def enabled():
    return os.environ.get("BILLING_ENABLED") == "1" and bool(os.environ.get("STRIPE_WEBHOOK_SECRET"))


def _env(name):
    return os.environ.get(name, "")


def price_map():
    """price id -> (tier, interval). Built from env so test and live prices never mix."""
    m = {}
    for var, tier, interval in (("STRIPE_PRICE_PRO", "pro", "month"), ("STRIPE_PRICE_PRO_MONTH", "pro", "month"), ("STRIPE_PRICE_PRO_YEAR", "pro", "year"),
                                ("STRIPE_PRICE_TEAM", "bulk", "month"), ("STRIPE_PRICE_TEAM_MONTH", "bulk", "month"), ("STRIPE_PRICE_TEAM_YEAR", "bulk", "year")):
        if _env(var):
            m[_env(var)] = (tier, interval)
    return m


def monthly_plans():
    """Plans whose monthly price id is configured, in display order: [(plan, label, price text, calls text)]. Empty until the env is set."""
    have = {(t, i) for t, i in price_map().values()}
    out = []
    if ("pro", "month") in have:
        out.append(("pro", "Pro", "$29 per month", "10,000 calls a month, 120 a minute, FDA change webhooks & email alerts, commercial use"))
    if ("bulk", "month") in have:
        out.append(("team", "Team", "$79 per month", "50,000 calls a month, 300 a minute, FDA change webhooks & email alerts, bulk CSV export"))
    return out


def _db():
    c = keys._db()
    c.executescript(
        "CREATE TABLE IF NOT EXISTS billing_customers (customer_id TEXT PRIMARY KEY, subscription_id TEXT, email TEXT, tier TEXT, status TEXT, key_hash TEXT, updated_at TEXT);"
        "CREATE TABLE IF NOT EXISTS stripe_events (event_id TEXT PRIMARY KEY, type TEXT, received_at TEXT);"
        "CREATE TABLE IF NOT EXISTS pending_reveal (session_id TEXT PRIMARY KEY, api_key TEXT, created_at REAL);")
    return c


def _now():
    return datetime.now(timezone.utc).isoformat()


# ---- signature -------------------------------------------------------------------------------------------------------
def verify_signature(payload, header, secret, tolerance=TOLERANCE, now=None):
    """payload = RAW request bytes. header = Stripe-Signature value 't=...,v1=...'. Returns True only for a valid, fresh v1 signature.
    Unknown parts (v0, debug fields) are ignored; any one valid v1 passes (Stripe sends two while a secret is being rotated)."""
    if not header or not secret:
        return False
    t, sigs = None, []
    for part in header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            t = v
        elif k == "v1":
            sigs.append(v)
    if not t or not sigs or not t.isdigit():
        return False
    if abs((now or time.time()) - int(t)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), t.encode() + b"." + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


def sign(payload, secret, t=None):
    """Helper for tests and local replay: builds a valid Stripe-Signature header."""
    t = str(int(t or time.time()))
    return "t=%s,v1=%s" % (t, hmac.new(secret.encode(), t.encode() + b"." + payload, hashlib.sha256).hexdigest())


# ---- Stripe REST (replaceable in tests) -------------------------------------------------------------------------------
def http_post(path, data):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(API + path, data=body, method="POST",
                                 headers={"Authorization": "Bearer " + _env("STRIPE_SECRET_KEY"), "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError("Stripe error %d: %s" % (e.code, e.read()[:300].decode("utf-8", "replace")))


def create_checkout(plan, interval, email=None):
    """plan: pro|team, interval: month|year. Returns the hosted Checkout URL."""
    tier = {"pro": "pro", "team": "bulk"}.get(plan)
    price = next((p for p, (t, i) in price_map().items() if t == tier and i == interval), None)
    if not tier or not price:
        raise ValueError("Unknown plan or interval.")
    if not _env("STRIPE_SECRET_KEY"):
        raise RuntimeError("Billing is not configured.")
    site = _env("SITE_URL").rstrip("/") or "https://labelclerk.com"
    d = {"mode": "subscription", "line_items[0][price]": price, "line_items[0][quantity]": "1",
         "success_url": site + "/billing/success/?session_id={CHECKOUT_SESSION_ID}", "cancel_url": site + "/#pricing",
         "metadata[tier]": tier, "subscription_data[metadata][tier]": tier, "billing_address_collection": "auto"}
    if email:
        d["customer_email"] = email
    return http_post("/checkout/sessions", d)["url"]


def create_portal(api_key):
    """Customer Portal link for the holder of an API key (cancel, upgrade, card, invoices)."""
    c = _db()
    r = c.execute("SELECT customer_id FROM billing_customers WHERE key_hash=?", (keys.h(api_key),)).fetchone()
    c.close()
    if not r:
        raise LookupError("This key has no paid subscription.")
    site = _env("SITE_URL").rstrip("/") or "https://labelclerk.com"
    return http_post("/billing_portal/sessions", {"customer": r[0], "return_url": site + "/#pricing"})["url"]


# ---- webhook handling --------------------------------------------------------------------------------------------------
def _tier_from_sub(sub):
    try:
        pid = sub["items"]["data"][0]["price"]["id"]
    except (KeyError, IndexError, TypeError):
        pid = None
    hit = price_map().get(pid)
    return hit[0] if hit else (sub.get("metadata") or {}).get("tier")


def _set_key(c, key_hash, tier, active):
    if key_hash:
        c.execute("UPDATE api_keys SET tier=?, active=? WHERE key_hash=?", (tier, 1 if active else 0, key_hash))


def _downgrade(c, key_hash):
    """Subscription over: the key goes back to the Free plan (1,000 calls a month) and keeps working. If the same email already holds another
    active free key (the database allows one per email), this key is switched off instead, so nobody ends up with two free keys."""
    if not key_hash:
        return "none"
    webhooks.pause_for_key(c, key_hash)
    alerts.pause_for_key(c, key_hash)
    try:
        c.execute("UPDATE api_keys SET tier='free', active=1 WHERE key_hash=?", (key_hash,))
        return "free"
    except sqlite3.IntegrityError:
        c.execute("UPDATE api_keys SET active=0 WHERE key_hash=?", (key_hash,))
        return "off"


def handle_event(ev):
    """Apply one verified Stripe event. Returns a short result string. Safe to call twice with the same event id."""
    c = _db()
    try:
        if c.execute("SELECT 1 FROM stripe_events WHERE event_id=?", (ev["id"],)).fetchone():
            return "duplicate"
        typ, obj = ev["type"], ev["data"]["object"]
        res = "ignored"
        if typ == "checkout.session.completed":
            res = _checkout_completed(c, obj)
        elif typ in ("customer.subscription.updated", "customer.subscription.created"):
            res = _sub_changed(c, obj)
        elif typ == "customer.subscription.deleted":
            res = _sub_ended(c, obj)
        elif typ == "invoice.payment_failed":
            cid = obj.get("customer")
            c.execute("UPDATE billing_customers SET status='past_due', updated_at=? WHERE customer_id=? AND status IN ('active','trialing')", (_now(), cid))
            res = "payment_failed_recorded"   # access stays; Stripe retries, then sends subscription.updated/deleted if it gives up
        c.execute("INSERT INTO stripe_events VALUES (?,?,?)", (ev["id"], typ, _now()))
        c.commit()
        return res
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def _checkout_completed(c, s):
    if s.get("mode") != "subscription" or s.get("payment_status") not in ("paid", "no_payment_required"):
        return "ignored_not_paid_subscription"
    cid, sub_id = s.get("customer"), s.get("subscription")
    email = ((s.get("customer_details") or {}).get("email")) or s.get("customer_email")
    row = c.execute("SELECT tier, status, key_hash FROM billing_customers WHERE customer_id=?", (cid,)).fetchone()
    tier = (s.get("metadata") or {}).get("tier") or (row[0] if row else None)
    if tier not in ("pro", "bulk"):
        return "ignored_unknown_tier"
    if row and row[2]:                                  # returning customer: re-activate the same key at the new tier
        _set_key(c, row[2], tier, True)
        c.execute("UPDATE billing_customers SET subscription_id=?, tier=?, status='active', updated_at=? WHERE customer_id=?", (sub_id, tier, _now(), cid))
        return "upgraded_existing_key"
    import secrets
    api_key = "fdi_" + secrets.token_urlsafe(24)       # raw key exists only here and on the success page; the DB keeps the sha256
    kh = keys.h(api_key)
    c.execute("INSERT INTO api_keys (key_hash, prefix, tier, label, created_at, active, email) VALUES (?,?,?,?,?,1,?)",
              (kh, api_key[:10], tier, "stripe:" + (cid or ""), _now(), (email or "").strip().lower() or None))   # same transaction as the customer row
    c.execute("INSERT OR REPLACE INTO billing_customers VALUES (?,?,?,?,?,?,?)", (cid, sub_id, email, tier, "active", kh, _now()))
    c.execute("INSERT OR REPLACE INTO pending_reveal VALUES (?,?,?)", (s["id"], api_key, time.time()))
    return "issued_key"


def _sub_changed(c, sub):
    cid, status = sub.get("customer"), sub.get("status")
    tier = _tier_from_sub(sub)
    row = c.execute("SELECT key_hash FROM billing_customers WHERE customer_id=?", (cid,)).fetchone()
    if tier not in ("pro", "bulk"):
        return "ignored_unknown_price"
    if not row:                                         # updated arrived before checkout.session.completed: remember it, key comes with the checkout event
        c.execute("INSERT INTO billing_customers VALUES (?,?,?,?,?,?,?)", (cid, sub.get("id"), None, tier, status, None, _now()))
        return "recorded_before_checkout"
    alive = status in LIVE_STATUSES
    if alive:
        _set_key(c, row[0], tier, True)
    else:
        _downgrade(c, row[0])
    c.execute("UPDATE billing_customers SET subscription_id=?, tier=?, status=?, updated_at=? WHERE customer_id=?", (sub.get("id"), tier, status, _now(), cid))
    return "tier_%s_%s" % (tier, "active" if alive else "downgraded")


def _sub_ended(c, sub):
    cid = sub.get("customer")
    row = c.execute("SELECT key_hash FROM billing_customers WHERE customer_id=?", (cid,)).fetchone()
    if not row:
        return "ignored_unknown_customer"
    r = _downgrade(c, row[0])                          # back to Free, key keeps working; a new checkout puts the same key on the paid tier again
    c.execute("UPDATE billing_customers SET status='canceled', updated_at=? WHERE customer_id=?", (_now(), cid))
    return "downgraded" if r == "free" else "ended_key_off"


def take_reveal(session_id):
    """Return the raw API key for a Checkout session ONCE, then delete it. None if not ready, already shown or expired."""
    c = _db()
    c.execute("DELETE FROM pending_reveal WHERE created_at < ?", (time.time() - REVEAL_TTL,))
    r = c.execute("SELECT api_key FROM pending_reveal WHERE session_id=?", (session_id,)).fetchone()
    if r:
        c.execute("DELETE FROM pending_reveal WHERE session_id=?", (session_id,))
    c.commit(); c.close()
    return r[0] if r else None
