"""Paid-tier FDA change webhooks (Pro and Team plans). Stdlib-only Python, SQLite storage in keys.db.
CLI: python3 -m fdaapi.webhooks dispatch
"""
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import keys, store

PAID_TIERS = {"pro": 5, "bulk": 20}
TIER_NAMES = {"pro": "Pro", "bulk": "Team"}
MAX_FAILURES = 5
DELIVERY_TIMEOUT = 10
MAX_URL_LENGTH = 2048
MAX_FILTER_ITEMS = 50
MAX_BATCH_EVENTS = 200
BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _allow_localhost(flag=None):
    if flag is not None:
        return bool(flag)
    return os.environ.get("WEBHOOK_ALLOW_LOCALHOST") == "1"


def _db(keys_db=None):
    p = Path(keys_db) if keys_db else keys.KEYS_DB
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.executescript(
        "CREATE TABLE IF NOT EXISTS webhooks ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  key_hash TEXT NOT NULL,"
        "  url TEXT NOT NULL,"
        "  secret TEXT NOT NULL,"
        "  datasets TEXT,"
        "  cas TEXT,"
        "  grn TEXT,"
        "  active INTEGER NOT NULL DEFAULT 1,"
        "  failure_count INTEGER NOT NULL DEFAULT 0,"
        "  last_event_id INTEGER NOT NULL DEFAULT 0,"
        "  created_at TEXT NOT NULL,"
        "  updated_at TEXT NOT NULL"
        ");"
        "CREATE INDEX IF NOT EXISTS ix_webhooks_key_hash ON webhooks(key_hash);"
        "CREATE INDEX IF NOT EXISTS ix_webhooks_active ON webhooks(active);"
        "CREATE TABLE IF NOT EXISTS webhook_deliveries ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  webhook_id INTEGER NOT NULL,"
        "  event_id INTEGER,"
        "  status_code INTEGER,"
        "  error TEXT,"
        "  delivered_at TEXT NOT NULL"
        ");"
        "CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_wh ON webhook_deliveries(webhook_id, id DESC);"
    )
    c.commit()
    return c


def pause_for_key(c, key_hash):
    """Pause all active webhooks for a key when its paid subscription ends. Uses caller's SQLite connection."""
    if not key_hash:
        return 0
    has = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='webhooks'").fetchone()
    if not has:
        return 0
    cur = c.execute("UPDATE webhooks SET active=0, updated_at=? WHERE key_hash=? AND active=1", (_now(), key_hash))
    return cur.rowcount


def _check_ip_public(ip):
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        _check_ip_public(ip.ipv4_mapped)
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        raise ValueError("Webhook URL resolves to a non-public IP address, which is not allowed.")


def validate_url(url, allow_localhost=None):
    """Validate a webhook target URL (HTTPS only + SSRF guard). Returns normalized URL or raises ValueError."""
    if not isinstance(url, str):
        raise ValueError("Webhook url must be a string.")
    url = url.strip()
    if not url or len(url) > MAX_URL_LENGTH:
        raise ValueError("Webhook url must be between 1 and %d characters." % MAX_URL_LENGTH)
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("Webhook url must not contain whitespace or control characters.")

    u = urllib.parse.urlsplit(url)
    scheme = (u.scheme or "").lower()
    host = (u.hostname or "").strip().lower()
    if not host:
        raise ValueError("Webhook url must include a hostname.")
    if u.username is not None or u.password is not None:
        raise ValueError("Webhook url must not contain embedded credentials.")
    try:
        port = u.port
    except ValueError:
        raise ValueError("Webhook url has an invalid port.")

    local_ok = _allow_localhost(allow_localhost)
    is_local_host = host in ("127.0.0.1", "localhost", "::1")
    if local_ok and is_local_host and scheme in ("http", "https"):
        return url

    if scheme != "https":
        raise ValueError("Webhook url must use https://.")
    if host in BLOCKED_HOSTNAMES or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Webhook url hostname is not allowed.")

    # Literal IP check
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        _check_ip_public(ip)
        return url

    # DNS resolution check (guards against internal/private/metadata DNS targets)
    try:
        infos = socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("Webhook url hostname could not be resolved.")
    if not infos:
        raise ValueError("Webhook url hostname could not be resolved.")
    for fam, _, _, _, sockaddr in infos:
        addr = sockaddr[0]
        if "%" in addr:
            addr = addr.split("%", 1)[0]
        _check_ip_public(ipaddress.ip_address(addr))
    return url


def _norm_list(val, field_name):
    if val is None or val == "" or val == []:
        return None
    if isinstance(val, str):
        items = [val]
    elif isinstance(val, list):
        items = val
    else:
        raise ValueError("%s must be a list of strings." % field_name)
    out = []
    seen = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError("%s entries must be strings." % field_name)
        s = item.strip()
        if not s:
            continue
        if s not in seen:
            seen.add(s)
            out.append(s)
    if len(out) > MAX_FILTER_ITEMS:
        raise ValueError("%s supports at most %d entries." % (field_name, MAX_FILTER_ITEMS))
    return out or None


def _validate_filters(datasets=None, cas=None, grn=None):
    ds_list = _norm_list(datasets, "datasets")
    if ds_list:
        known = set(store.dataset_names())
        bad = [d for d in ds_list if d not in known]
        if bad:
            raise ValueError("Unknown dataset(s): %s. Use GET /v1/datasets for valid names." % ", ".join(bad))

    cas_list = _norm_list(cas, "cas")
    if cas_list:
        for c in cas_list:
            if len(c) > 40:
                raise ValueError("CAS filter value is too long: %s" % c[:40])

    grn_raw = _norm_list(grn, "grn")
    grn_list = None
    if grn_raw:
        grn_list = []
        seen = set()
        for g in grn_raw:
            ng = store.norm_grn(g)
            if ng is None:
                raise ValueError("Invalid GRN filter value: %s (expected digits, e.g. 1232 or GRN 001232)." % g)
            if ng not in seen:
                seen.add(ng)
                grn_list.append(ng)
    return ds_list, cas_list, grn_list


def sign_payload(secret, body_bytes):
    """Compute X-LabelClerk-Signature header value: sha256=<hex HMAC-SHA256(secret, body_bytes)>."""
    mac = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return "sha256=" + mac


def verify_signature(secret, body_bytes, signature_header):
    """Constant-time check for an X-LabelClerk-Signature header."""
    if not secret or not signature_header or not isinstance(signature_header, str):
        return False
    expected = sign_payload(secret, body_bytes)
    return hmac.compare_digest(expected, signature_header.strip())


def _current_max_event_id(fda_db=None):
    p = Path(fda_db) if fda_db else store.DB_PATH
    if not p.exists():
        return 0
    c = sqlite3.connect("file:%s?mode=ro" % str(p), uri=True)
    try:
        has = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='change_events'").fetchone()
        if not has:
            return 0
        row = c.execute("SELECT COALESCE(MAX(event_id), 0) FROM change_events").fetchone()
        return int(row[0] or 0)
    finally:
        c.close()


def _row_to_dict(r, include_secret=False, last_delivery=None):
    out = {
        "id": r["id"],
        "url": r["url"],
        "datasets": json.loads(r["datasets"]) if r["datasets"] else [],
        "cas": json.loads(r["cas"]) if r["cas"] else [],
        "grn": json.loads(r["grn"]) if r["grn"] else [],
        "active": bool(r["active"]),
        "failure_count": r["failure_count"],
        "last_event_id": r["last_event_id"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }
    if include_secret:
        out["secret"] = r["secret"]
    if last_delivery is not None:
        out["last_delivery"] = last_delivery
    return out


def create_webhook(key_hash, tier, url, datasets=None, cas=None, grn=None, allow_localhost=None, keys_db=None, fda_db=None):
    if tier not in PAID_TIERS:
        raise PermissionError(
            "FDA change webhooks are available on the Pro ($29/mo) and Team ($79/mo) plans. Upgrade at /billing/plans/."
        )
    url = validate_url(url, allow_localhost=allow_localhost)
    ds_list, cas_list, grn_list = _validate_filters(datasets=datasets, cas=cas, grn=grn)
    cap = PAID_TIERS[tier]
    now = _now()
    secret = "whsec_" + secrets.token_urlsafe(32)
    last_eid = _current_max_event_id(fda_db=fda_db)

    c = _db(keys_db)
    try:
        cnt = c.execute("SELECT COUNT(*) FROM webhooks WHERE key_hash=?", (key_hash,)).fetchone()[0]
        if cnt >= cap:
            raise PermissionError(
                "Webhook limit reached for the %s plan (max %d). Delete an existing webhook or upgrade at /billing/plans/."
                % (TIER_NAMES.get(tier, tier), cap)
            )
        cur = c.execute(
            "INSERT INTO webhooks (key_hash, url, secret, datasets, cas, grn, active, failure_count, last_event_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)",
            (
                key_hash,
                url,
                secret,
                json.dumps(ds_list) if ds_list else None,
                json.dumps(cas_list) if cas_list else None,
                json.dumps(grn_list) if grn_list else None,
                last_eid,
                now,
                now,
            ),
        )
        wh_id = cur.lastrowid
        c.commit()
        row = c.execute("SELECT * FROM webhooks WHERE id=?", (wh_id,)).fetchone()
        return _row_to_dict(row, include_secret=True)
    finally:
        c.close()


def list_webhooks(key_hash, keys_db=None):
    c = _db(keys_db)
    try:
        rows = c.execute("SELECT * FROM webhooks WHERE key_hash=? ORDER BY id ASC", (key_hash,)).fetchall()
        out = []
        for r in rows:
            d = c.execute(
                "SELECT id, event_id, status_code, error, delivered_at FROM webhook_deliveries "
                "WHERE webhook_id=? ORDER BY id DESC LIMIT 1",
                (r["id"],),
            ).fetchone()
            last_del = dict(d) if d else None
            item = _row_to_dict(r, include_secret=False)
            item["last_delivery"] = last_del
            out.append(item)
        return out
    finally:
        c.close()


def delete_webhook(key_hash, webhook_id, keys_db=None):
    c = _db(keys_db)
    try:
        cur = c.execute("DELETE FROM webhooks WHERE id=? AND key_hash=?", (webhook_id, key_hash))
        if cur.rowcount:
            c.execute("DELETE FROM webhook_deliveries WHERE webhook_id=?", (webhook_id,))
        c.commit()
        return bool(cur.rowcount)
    finally:
        c.close()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_signed(url, secret, event_name, payload_dict, timeout=DELIVERY_TIMEOUT, allow_localhost=None):
    delivery_id = payload_dict.get("delivery_id") or uuid.uuid4().hex
    payload_dict["delivery_id"] = delivery_id
    try:
        validate_url(url, allow_localhost=allow_localhost)
    except ValueError as e:
        return False, None, str(e), delivery_id

    body = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sig = sign_payload(secret, body)
    ts = str(int(time.time()))
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "LabelClerk-Webhooks/1.0 (+https://labelclerk.com/docs/)",
            "X-LabelClerk-Event": event_name,
            "X-LabelClerk-Delivery": delivery_id,
            "X-LabelClerk-Timestamp": ts,
            "X-LabelClerk-Signature": sig,
        },
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", resp.getcode())
            if 200 <= code < 300:
                return True, code, None, delivery_id
            return False, code, "HTTP %d" % code, delivery_id
    except urllib.error.HTTPError as e:
        return False, e.code, "HTTP %d" % e.code, delivery_id
    except Exception as e:
        return False, None, ("%s: %s" % (type(e).__name__, str(e)))[:300], delivery_id


def send_test_ping(key_hash, webhook_id, timeout=DELIVERY_TIMEOUT, allow_localhost=None, keys_db=None):
    c = _db(keys_db)
    try:
        row = c.execute("SELECT * FROM webhooks WHERE id=? AND key_hash=?", (webhook_id, key_hash)).fetchone()
        if not row:
            return None
        payload = {
            "event": "ping",
            "webhook_id": row["id"],
            "sent_at": _now(),
            "message": "Test delivery from Label Clerk FDA change webhooks.",
            "disclaimer": store.DISCLAIMER,
        }
        ok, code, err, delivery_id = _post_signed(
            row["url"], row["secret"], "ping", payload, timeout=timeout, allow_localhost=allow_localhost
        )
        c.execute(
            "INSERT INTO webhook_deliveries (webhook_id, event_id, status_code, error, delivered_at) VALUES (?, 0, ?, ?, ?)",
            (row["id"], code, err, _now()),
        )
        c.commit()
        return {
            "webhook_id": row["id"],
            "delivered": ok,
            "status_code": code,
            "error": err,
            "delivery_id": delivery_id,
        }
    finally:
        c.close()


def event_matches(ev, datasets=None, cas=None, grn=None):
    if datasets:
        if ev.get("dataset") not in datasets:
            return False
    if cas:
        ev_cas = (ev.get("cas") or "").strip()
        if ev_cas not in cas:
            return False
    if grn:
        ev_grn = store.norm_grn(ev.get("grn") or "")
        if ev_grn not in grn:
            return False
    return True


def dispatch_pending(fda_db=None, keys_db=None, timeout=DELIVERY_TIMEOUT, max_failures=MAX_FAILURES, allow_localhost=None):
    """Deliver pending change_events from fda.db to all active webhooks in keys.db."""
    summary = {"checked": 0, "delivered": 0, "failed": 0, "disabled": 0, "skipped": 0}
    fda_path = Path(fda_db) if fda_db else store.DB_PATH
    if not fda_path.exists():
        return summary

    fc = sqlite3.connect("file:%s?mode=ro" % str(fda_path), uri=True)
    fc.row_factory = sqlite3.Row
    kc = _db(keys_db)
    try:
        has = fc.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='change_events'").fetchone()
        if not has:
            return summary

        hooks = kc.execute("SELECT * FROM webhooks WHERE active=1 ORDER BY id ASC").fetchall()
        for wh in hooks:
            summary["checked"] += 1
            ds_f = set(json.loads(wh["datasets"])) if wh["datasets"] else None
            cas_f = set(json.loads(wh["cas"])) if wh["cas"] else None
            grn_f = set(json.loads(wh["grn"])) if wh["grn"] else None

            raw_events = [
                dict(r)
                for r in fc.execute(
                    "SELECT event_id, run_id, entity_type, entity_id, dataset, cas, grn, change, field, "
                    "old_val, new_val, detected_at, source_url, as_of_date "
                    "FROM change_events WHERE event_id > ? ORDER BY event_id ASC",
                    (wh["last_event_id"],),
                ).fetchall()
            ]
            if not raw_events:
                summary["skipped"] += 1
                continue

            max_seen_id = raw_events[-1]["event_id"]
            matched = [ev for ev in raw_events if event_matches(ev, ds_f, cas_f, grn_f)]
            if not matched:
                kc.execute(
                    "UPDATE webhooks SET last_event_id=?, updated_at=? WHERE id=?",
                    (max_seen_id, _now(), wh["id"]),
                )
                kc.commit()
                summary["skipped"] += 1
                continue

            # Deliver in batches of MAX_BATCH_EVENTS
            failures = int(wh["failure_count"])
            for i in range(0, len(matched), MAX_BATCH_EVENTS):
                batch = matched[i : i + MAX_BATCH_EVENTS]
                batch_max_id = batch[-1]["event_id"]
                is_last_batch = (i + MAX_BATCH_EVENTS) >= len(matched)
                new_cursor = max_seen_id if is_last_batch else batch_max_id

                payload = {
                    "event": "changes",
                    "webhook_id": wh["id"],
                    "sent_at": _now(),
                    "count": len(batch),
                    "changes": batch,
                    "disclaimer": store.DISCLAIMER,
                }
                ok, code, err, _ = _post_signed(
                    wh["url"], wh["secret"], "changes", payload, timeout=timeout, allow_localhost=allow_localhost
                )
                now = _now()
                kc.execute(
                    "INSERT INTO webhook_deliveries (webhook_id, event_id, status_code, error, delivered_at) VALUES (?, ?, ?, ?, ?)",
                    (wh["id"], batch_max_id, code, err, now),
                )
                if ok:
                    failures = 0
                    kc.execute(
                        "UPDATE webhooks SET last_event_id=?, failure_count=0, updated_at=? WHERE id=?",
                        (new_cursor, now, wh["id"]),
                    )
                    kc.commit()
                    summary["delivered"] += 1
                else:
                    failures += 1
                    disabled = 1 if failures >= max_failures else 0
                    kc.execute(
                        "UPDATE webhooks SET failure_count=?, active=?, updated_at=? WHERE id=?",
                        (failures, 0 if disabled else 1, now, wh["id"]),
                    )
                    kc.commit()
                    summary["failed"] += 1
                    if disabled:
                        summary["disabled"] += 1
                    break
        return summary
    finally:
        fc.close()
        kc.close()


if __name__ == "__main__":
    cmd = sys.argv[1:]
    if cmd[:1] == ["dispatch"]:
        res = dispatch_pending()
        print(json.dumps(res, indent=1))
    else:
        print(__doc__)
