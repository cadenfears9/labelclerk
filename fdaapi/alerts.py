"""Paid-tier daily/weekly FDA & US state food-additive 'what changed' email alerts (Pro and Team plans).
Stdlib-only Python, SQLite storage in keys.db, pluggable $0 transport (dry_run | smtp | resend).
CLI: python3 -m fdaapi.alerts --cadence daily|weekly [--dry-run]
"""
import argparse
import html
import json
import os
import re
import smtplib
import secrets
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from . import keys, store

PAID_TIERS = {"pro": 5, "bulk": 20}
TIER_NAMES = {"pro": "Pro", "bulk": "Team"}
VALID_CADENCES = ("daily", "weekly")
VALID_TRANSPORTS = ("dry_run", "smtp", "resend")
MAX_FAILURES = 5
MAX_FILTER_ITEMS = 50
MAX_EVENTS_IN_DIGEST = 50
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
SITE_URL = "https://labelclerk.com"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _db(keys_db=None):
    p = Path(keys_db) if keys_db else keys.KEYS_DB
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.executescript(
        "CREATE TABLE IF NOT EXISTS email_alerts ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  key_id TEXT NOT NULL,"
        "  email TEXT NOT NULL,"
        "  cadence TEXT NOT NULL,"
        "  datasets_json TEXT,"
        "  cas_numbers_json TEXT,"
        "  grn_numbers_json TEXT,"
        "  states_json TEXT,"
        "  include_catalysts INTEGER NOT NULL DEFAULT 1,"
        "  active INTEGER NOT NULL DEFAULT 1,"
        "  created_at TEXT NOT NULL,"
        "  last_sent_at TEXT,"
        "  consecutive_failures INTEGER NOT NULL DEFAULT 0,"
        "  unsubscribe_token TEXT"
        ");"
        "CREATE INDEX IF NOT EXISTS ix_email_alerts_key ON email_alerts(key_id);"
        "CREATE INDEX IF NOT EXISTS ix_email_alerts_active ON email_alerts(active, cadence);"
        "CREATE TABLE IF NOT EXISTS email_alert_deliveries ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  alert_id INTEGER NOT NULL,"
        "  run_id TEXT,"
        "  cadence TEXT NOT NULL,"
        "  status TEXT NOT NULL,"
        "  item_count INTEGER NOT NULL DEFAULT 0,"
        "  subject TEXT,"
        "  error TEXT,"
        "  created_at TEXT NOT NULL"
        ");"
        "CREATE INDEX IF NOT EXISTS ix_email_alert_deliveries_alert ON email_alert_deliveries(alert_id, id DESC);"
    )
    if "unsubscribe_token" not in [r[1] for r in c.execute("PRAGMA table_info(email_alerts)")]:   # databases created before unsubscribe links
        c.execute("ALTER TABLE email_alerts ADD COLUMN unsubscribe_token TEXT")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_email_alerts_unsub ON email_alerts(unsubscribe_token) WHERE unsubscribe_token IS NOT NULL")
    c.commit()
    return c


def pause_for_key(c, key_hash):
    """Pause all active email alerts for a key when its paid subscription ends. Uses caller's SQLite connection."""
    if not key_hash:
        return 0
    has = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='email_alerts'").fetchone()
    if not has:
        return 0
    cur = c.execute("UPDATE email_alerts SET active=0 WHERE key_id=? AND active=1", (key_hash,))
    return cur.rowcount


def validate_email(email):
    if not isinstance(email, str):
        raise ValueError("Field 'email' must be a string.")
    e = email.strip().lower()
    if not e or len(e) > 200 or not EMAIL_RE.fullmatch(e):
        raise ValueError("Field 'email' must be a valid email address.")
    return e


def validate_cadence(cadence):
    if not isinstance(cadence, str):
        raise ValueError("Field 'cadence' must be 'daily' or 'weekly'.")
    c = cadence.strip().lower()
    if c not in VALID_CADENCES:
        raise ValueError("Field 'cadence' must be 'daily' or 'weekly'.")
    return c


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
        raise ValueError("%s accepts at most %d items." % (field_name, MAX_FILTER_ITEMS))
    return out or None


def _norm_grn_list(val):
    items = _norm_list(val, "grn_numbers")
    if not items:
        return None
    out = []
    seen = set()
    for item in items:
        g = store.norm_grn(item)
        if not g:
            raise ValueError("Invalid GRN filter '%s'." % item)
        if g not in seen:
            seen.add(g)
            out.append(g)
    return out


def _norm_states_list(val):
    items = _norm_list(val, "states")
    if not items:
        return None
    return [s.strip() for s in items]


def _row_to_dict(r, deliveries=None):
    d = {
        "id": r["id"],
        "email": r["email"],
        "cadence": r["cadence"],
        "datasets": json.loads(r["datasets_json"]) if r["datasets_json"] else [],
        "cas_numbers": json.loads(r["cas_numbers_json"]) if r["cas_numbers_json"] else [],
        "grn_numbers": json.loads(r["grn_numbers_json"]) if r["grn_numbers_json"] else [],
        "states": json.loads(r["states_json"]) if r["states_json"] else [],
        "include_catalysts": bool(r["include_catalysts"]),
        "active": bool(r["active"]),
        "created_at": r["created_at"],
        "last_sent_at": r["last_sent_at"],
        "consecutive_failures": r["consecutive_failures"],
        "unsubscribe_token": r["unsubscribe_token"] if "unsubscribe_token" in r.keys() else None,
    }
    if deliveries is not None:
        d["recent_deliveries"] = deliveries
    return d


def create_alert(
    key_hash,
    tier,
    email,
    cadence="weekly",
    datasets=None,
    cas_numbers=None,
    grn_numbers=None,
    states=None,
    include_catalysts=True,
    keys_db=None,
):
    if tier not in PAID_TIERS:
        raise PermissionError("Email change alerts require a Pro ($29/mo) or Team ($79/mo) plan. Upgrade at /billing/plans/.")
    clean_email = validate_email(email)
    clean_cadence = validate_cadence(cadence)
    ds_list = _norm_list(datasets, "datasets")
    if ds_list:
        valid_ds = set(store.dataset_names())
        bad = [d for d in ds_list if d not in valid_ds]
        if bad:
            raise ValueError("Unknown dataset(s): %s." % ", ".join(bad))
    cas_list = _norm_list(cas_numbers, "cas_numbers")
    grn_list = _norm_grn_list(grn_numbers)
    state_list = _norm_states_list(states)
    inc_cat = 1 if include_catalysts is None or bool(include_catalysts) else 0

    limit = PAID_TIERS[tier]
    c = _db(keys_db)
    try:
        cnt = c.execute("SELECT COUNT(*) FROM email_alerts WHERE key_id=?", (key_hash,)).fetchone()[0]
        if cnt >= limit:
            raise PermissionError(
                "Plan limit reached: %s allows up to %d email alert subscriptions."
                % (TIER_NAMES.get(tier, tier), limit)
            )
        now = _now()
        cur = c.execute(
            "INSERT INTO email_alerts "
            "(key_id, email, cadence, datasets_json, cas_numbers_json, grn_numbers_json, states_json, include_catalysts, active, created_at, last_sent_at, consecutive_failures) "
            "VALUES (?,?,?,?,?,?,?,?,1,?,NULL,0)",
            (
                key_hash,
                clean_email,
                clean_cadence,
                json.dumps(ds_list) if ds_list else None,
                json.dumps(cas_list) if cas_list else None,
                json.dumps(grn_list) if grn_list else None,
                json.dumps(state_list) if state_list else None,
                inc_cat,
                now,
            ),
        )
        alert_id = cur.lastrowid
        c.commit()
        row = c.execute("SELECT * FROM email_alerts WHERE id=?", (alert_id,)).fetchone()
        return _row_to_dict(row, deliveries=[])
    finally:
        c.close()


def list_alerts(key_hash, keys_db=None, delivery_limit=5):
    c = _db(keys_db)
    try:
        rows = c.execute("SELECT * FROM email_alerts WHERE key_id=? ORDER BY id DESC", (key_hash,)).fetchall()
        out = []
        for r in rows:
            dels = [
                dict(d)
                for d in c.execute(
                    "SELECT id, run_id, cadence, status, item_count, subject, error, created_at "
                    "FROM email_alert_deliveries WHERE alert_id=? ORDER BY id DESC LIMIT ?",
                    (r["id"], delivery_limit),
                ).fetchall()
            ]
            out.append(_row_to_dict(r, deliveries=dels))
        return out
    finally:
        c.close()


def delete_alert(key_hash, alert_id, keys_db=None):
    c = _db(keys_db)
    try:
        cur = c.execute("DELETE FROM email_alerts WHERE id=? AND key_id=?", (int(alert_id), key_hash))
        if cur.rowcount:
            c.execute("DELETE FROM email_alert_deliveries WHERE alert_id=?", (int(alert_id),))
        c.commit()
        return cur.rowcount > 0
    finally:
        c.close()


def _matches_event(alert, ev):
    ds_filter = alert.get("datasets") or []
    cas_filter = alert.get("cas_numbers") or []
    grn_filter = alert.get("grn_numbers") or []
    if ds_filter and ev.get("dataset") not in ds_filter:
        return False
    if cas_filter and ev.get("cas") not in cas_filter:
        return False
    if grn_filter and str(ev.get("grn") or "") not in grn_filter:
        return False
    return True


def _matches_state(alert_states, jurisdiction, state_code=None):
    if not alert_states:
        return True
    wanted = {s.strip().lower() for s in alert_states}
    if (jurisdiction or "").strip().lower() in wanted:
        return True
    if state_code and state_code.strip().lower() in wanted:
        return True
    return False


def _query_digest_items(alert, fda_db=None, since=None):
    db_path = Path(fda_db) if fda_db else store.DB_PATH
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        events = []
        if "change_events" in tables:
            sql = (
                "SELECT event_id, run_id, entity_type, entity_id, dataset, cas, grn, change, field, "
                "old_val, new_val, detected_at, source_url, as_of_date "
                "FROM change_events"
            )
            args = []
            if since:
                sql += " WHERE detected_at >= ?"
                args.append(since)
            sql += " ORDER BY detected_at DESC, event_id DESC LIMIT 500"
            for r in conn.execute(sql, args).fetchall():
                ev = dict(r)
                if _matches_event(alert, ev):
                    events.append(ev)
                    if len(events) >= MAX_EVENTS_IN_DIGEST:
                        break

        catalysts = []
        if alert.get("include_catalysts", True) and "regulatory_catalysts" in tables:
            today = _today()
            for r in conn.execute(
                "SELECT id, catalyst_date, jurisdiction, title, citation, affected_substances_json, source_url, status_as_of, summary "
                "FROM regulatory_catalysts WHERE catalyst_date >= ? ORDER BY catalyst_date ASC LIMIT 20",
                (today,),
            ).fetchall():
                c_row = dict(r)
                c_row["affected_substances"] = json.loads(c_row.pop("affected_substances_json") or "[]")
                if alert.get("states") and not _matches_state(alert["states"], c_row["jurisdiction"]):
                    if "federal" not in c_row["jurisdiction"].lower():
                        continue
                if alert.get("cas_numbers"):
                    sub_cas = {s.get("cas_number") for s in c_row["affected_substances"] if s.get("cas_number")}
                    if sub_cas and not (sub_cas & set(alert["cas_numbers"])):
                        continue
                catalysts.append(c_row)

        state_rules = []
        if "state_additive_rules" in tables and (alert.get("states") or alert.get("cas_numbers")):
            for r in conn.execute(
                "SELECT id, jurisdiction, state_code, bill_or_citation, title, status, effective_date, scope, "
                "substance_name, cas_number, matched_substance_id, source_url, status_as_of, summary "
                "FROM state_additive_rules ORDER BY effective_date ASC, jurisdiction ASC"
            ).fetchall():
                sr = dict(r)
                if alert.get("states") and not _matches_state(alert["states"], sr["jurisdiction"], sr["state_code"]):
                    continue
                if alert.get("cas_numbers") and sr.get("cas_number") not in alert["cas_numbers"]:
                    continue
                state_rules.append(sr)
                if len(state_rules) >= 25:
                    break

        bi = {}
        if "build_info" in tables:
            bi = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM build_info").fetchall()}
        as_of = bi.get("state_laws_status_as_of") or (bi.get("built_at") or _today())[:10]
        return events, catalysts, state_rules, as_of
    finally:
        conn.close()


def unsubscribe_url(token):
    """Public one-alert unsubscribe link carried in every digest. The token is random per alert and reveals nothing about the key."""
    return "%s/alerts/unsubscribe/?token=%s" % (SITE_URL, token) if token else None


def unsubscribe_headers(token):
    """RFC 2369 / RFC 8058 headers so mail clients show a native Unsubscribe button. Empty if the alert has no token."""
    url = unsubscribe_url(token)
    if not url:
        return {}
    return {"List-Unsubscribe": "<%s>" % url, "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}


def ensure_unsubscribe_token(c, alert_id):
    """Return the alert's unsubscribe token, creating one on first use (covers alerts created before this feature)."""
    r = c.execute("SELECT unsubscribe_token FROM email_alerts WHERE id=?", (int(alert_id),)).fetchone()
    if r and r[0]:
        return r[0]
    tok = secrets.token_urlsafe(24)
    c.execute("UPDATE email_alerts SET unsubscribe_token=? WHERE id=?", (tok, int(alert_id)))
    return tok


def unsubscribe(token, keys_db=None):
    """Turn off the one alert that owns this token. Returns 'unsubscribed', 'already_off', or None for an unknown/invalid token."""
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", token):
        return None
    c = _db(keys_db)
    try:
        r = c.execute("SELECT id, active FROM email_alerts WHERE unsubscribe_token=?", (token,)).fetchone()
        if not r:
            return None
        if not r[1]:
            return "already_off"
        c.execute("UPDATE email_alerts SET active=0 WHERE id=?", (r[0],))
        c.commit()
        return "unsubscribed"
    finally:
        c.close()


def render_digest(alert, events, catalysts, state_rules, as_of_date=None):
    """Render plain-text and HTML 'what changed' digest. Returns (subject, text_body, html_body, item_count)."""
    as_of = as_of_date or _today()
    cadence = (alert.get("cadence") or "weekly").capitalize()
    item_count = len(events) + len(catalysts) + len(state_rules)
    subject = "Label Clerk %s Regulatory Change Digest (%d items, status as of %s)" % (cadence, item_count, as_of)

    lines = [
        "Label Clerk — %s Regulatory Change Digest" % cadence,
        "Status as of %s" % as_of,
        "",
    ]
    if events:
        lines.append("FDA INVENTORY CHANGES (%d)" % len(events))
        lines.append("-" * 40)
        for ev in events:
            ref = ev.get("dataset") or ev.get("entity_type")
            ident = ev.get("entity_id") or ""
            chg = ev.get("change") or "changed"
            fld = (" [%s]" % ev["field"]) if ev.get("field") else ""
            lines.append("- %s | %s (%s)%s" % (chg.upper(), ident, ref, fld))
            if ev.get("old_val") or ev.get("new_val"):
                lines.append("  Old: %s -> New: %s" % (str(ev.get("old_val") or "")[:120], str(ev.get("new_val") or "")[:120]))
            if ev.get("source_url"):
                lines.append("  Source: %s" % ev["source_url"])
        lines.append("")

    if catalysts:
        lines.append("UPCOMING REGULATORY CATALYSTS (%d)" % len(catalysts))
        lines.append("-" * 40)
        for cat in catalysts:
            lines.append("- %s | %s — %s" % (cat["catalyst_date"], cat["jurisdiction"], cat["title"]))
            lines.append("  Citation: %s (status as of %s)" % (cat["citation"], cat.get("status_as_of") or as_of))
            lines.append("  Source: %s" % cat["source_url"])
        lines.append("")

    if state_rules:
        lines.append("MATCHING US STATE FOOD-ADDITIVE RULES (%d)" % len(state_rules))
        lines.append("-" * 40)
        for sr in state_rules:
            cas_str = (" (CAS %s)" % sr["cas_number"]) if sr.get("cas_number") else ""
            lines.append("- %s %s | %s%s — effective %s" % (sr["jurisdiction"], sr["bill_or_citation"], sr["substance_name"], cas_str, sr["effective_date"]))
            lines.append("  Status: %s (status as of %s)" % (sr["status"], sr.get("status_as_of") or as_of))
            lines.append("  Source: %s" % sr["source_url"])
        lines.append("")

    if item_count == 0:
        lines.append("No matching FDA inventory changes or upcoming regulatory catalysts were recorded for this window.")
        lines.append("")

    lines.append("Browse full records: %s/changes/  |  State laws: %s/state-laws/" % (SITE_URL, SITE_URL))
    lines.append("")
    lines.append(store.DISCLAIMER)
    lines.append("Not legal counsel; confirm current statute and court status directly at the linked official sources.")
    unsub = unsubscribe_url(alert.get("unsubscribe_token"))
    if unsub:
        lines.append("")
        lines.append("Unsubscribe from this alert: %s" % unsub)
    text_body = "\n".join(lines)

    E = html.escape
    parts = [
        '<!doctype html><html lang="en"><body style="font-family:system-ui,-apple-system,sans-serif;color:#141a17;background:#f7f5f0;padding:24px;">',
        '<div style="max-width:680px;margin:0 auto;background:#ffffff;border:1px solid #d5ddd9;padding:24px;">',
        '<h1 style="margin:0 0 6px;font-size:20px;color:#0f3d2e;">Label Clerk — %s Regulatory Change Digest</h1>' % E(cadence),
        '<p style="margin:0 0 18px;color:#52615a;font-size:13px;">Status as of %s &middot; %d item(s)</p>' % (E(as_of), item_count),
    ]
    if events:
        parts.append('<h2 style="font-size:15px;border-bottom:1px solid #d5ddd9;padding-bottom:4px;">FDA Inventory Changes (%d)</h2><ul>' % len(events))
        for ev in events:
            fld = (" [%s]" % E(str(ev["field"]))) if ev.get("field") else ""
            src = (' <a href="%s">FDA source</a>' % E(ev["source_url"])) if ev.get("source_url") else ""
            parts.append("<li><strong>%s</strong> %s (%s)%s%s</li>" % (E((ev.get("change") or "").upper()), E(str(ev.get("entity_id") or "")), E(str(ev.get("dataset") or "")), fld, src))
        parts.append("</ul>")
    if catalysts:
        parts.append('<h2 style="font-size:15px;border-bottom:1px solid #d5ddd9;padding-bottom:4px;">Upcoming Regulatory Catalysts (%d)</h2><ul>' % len(catalysts))
        for cat in catalysts:
            parts.append(
                '<li><strong>%s</strong> (%s) — %s<br><small style="color:#52615a;">%s &middot; Status as of %s &middot; <a href="%s">Official source</a></small></li>'
                % (E(cat["catalyst_date"]), E(cat["jurisdiction"]), E(cat["title"]), E(cat["citation"]), E(cat.get("status_as_of") or as_of), E(cat["source_url"]))
            )
        parts.append("</ul>")
    if state_rules:
        parts.append('<h2 style="font-size:15px;border-bottom:1px solid #d5ddd9;padding-bottom:4px;">Matching US State Food-Additive Rules (%d)</h2><ul>' % len(state_rules))
        for sr in state_rules:
            cas_str = (" (CAS %s)" % E(sr["cas_number"])) if sr.get("cas_number") else ""
            parts.append(
                '<li><strong>%s %s</strong> — %s%s &middot; Effective %s<br><small style="color:#52615a;">%s &middot; Status as of %s &middot; <a href="%s">Official source</a></small></li>'
                % (E(sr["jurisdiction"]), E(sr["bill_or_citation"]), E(sr["substance_name"]), cas_str, E(sr["effective_date"]), E(sr["status"]), E(sr.get("status_as_of") or as_of), E(sr["source_url"]))
            )
        parts.append("</ul>")
    parts.append(
        '<p style="margin-top:20px;font-size:13px;"><a href="%s/changes/">Change log</a> &middot; <a href="%s/state-laws/">State laws</a> &middot; <a href="%s/alerts/">Manage alerts</a></p>'
        % (SITE_URL, SITE_URL, SITE_URL)
    )
    parts.append(
        '<p style="margin-top:16px;padding-top:12px;border-top:1px solid #d5ddd9;font-size:12px;color:#52615a;">%s Not legal counsel; confirm current statute and court status directly at the linked official sources.%s</p>'
        % (E(store.DISCLAIMER), (' <a href="%s">Unsubscribe from this alert</a>.' % E(unsub)) if unsub else "")
    )
    parts.append("</div></body></html>")
    html_body = "".join(parts)
    return subject, text_body, html_body, item_count


def send_email(to_email, subject, text_body, html_body, transport=None, headers=None):
    """Pluggable $0 transport. Defaults safely to 'dry_run' when ALERT_EMAIL_TRANSPORT is unset."""
    mode = (transport or os.environ.get("ALERT_EMAIL_TRANSPORT") or "dry_run").strip().lower()
    if mode not in VALID_TRANSPORTS:
        raise ValueError("Unsupported ALERT_EMAIL_TRANSPORT '%s'." % mode)
    from_email = (os.environ.get("ALERT_FROM_EMAIL") or "alerts@labelclerk.com").strip()
    if mode == "dry_run":
        return {"status": "dry_run", "transport": "dry_run", "error": None}
    if mode == "smtp":
        host = os.environ.get("ALERT_SMTP_HOST", "").strip()
        port = int(os.environ.get("ALERT_SMTP_PORT") or 587)
        user = os.environ.get("ALERT_SMTP_USER", "").strip()
        pw = os.environ.get("ALERT_SMTP_PASS", "")
        if not host:
            return {"status": "failed", "transport": "smtp", "error": "ALERT_SMTP_HOST is not configured"}
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = from_email
        msg["To"] = to_email
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")
        for hk, hv in (headers or {}).items():
            msg[hk] = hv
        try:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.starttls()
                if user:
                    s.login(user, pw)
                s.send_message(msg)
            return {"status": "sent", "transport": "smtp", "error": None}
        except Exception as e:
            return {"status": "failed", "transport": "smtp", "error": str(e)[:300]}
    if mode == "resend":
        api_key = os.environ.get("RESEND_API_KEY", "").strip()
        if not api_key:
            return {"status": "failed", "transport": "resend", "error": "RESEND_API_KEY is not configured"}
        payload = {
            "from": from_email,
            "to": [to_email],
            "subject": subject,
            "text": text_body,
            "html": html_body,
        }
        if headers:
            payload["headers"] = dict(headers)
        payload = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json", "User-Agent": "LabelClerk-Alerts/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if 200 <= resp.status < 300:
                    return {"status": "sent", "transport": "resend", "error": None}
                return {"status": "failed", "transport": "resend", "error": "HTTP %d" % resp.status}
        except urllib.error.HTTPError as e:
            return {"status": "failed", "transport": "resend", "error": "HTTP %d" % e.code}
        except Exception as e:
            return {"status": "failed", "transport": "resend", "error": str(e)[:300]}
    return {"status": "failed", "transport": mode, "error": "Unknown transport"}


def send_test_alert(key_hash, alert_id, keys_db=None, fda_db=None, transport=None):
    c = _db(keys_db)
    try:
        row = c.execute("SELECT * FROM email_alerts WHERE id=? AND key_id=?", (int(alert_id), key_hash)).fetchone()
        if not row:
            return None
        alert = _row_to_dict(row)
        alert["unsubscribe_token"] = ensure_unsubscribe_token(c, alert["id"])
        events, catalysts, state_rules, as_of = _query_digest_items(alert, fda_db=fda_db, since=None)
        subject, text_body, html_body, item_count = render_digest(alert, events, catalysts, state_rules, as_of_date=as_of)
        res = send_email(alert["email"], "[Test] " + subject, text_body, html_body, transport=transport, headers=unsubscribe_headers(alert["unsubscribe_token"]))
        now = _now()
        c.execute(
            "INSERT INTO email_alert_deliveries (alert_id, run_id, cadence, status, item_count, subject, error, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (alert["id"], "test", alert["cadence"], res["status"], item_count, "[Test] " + subject, res["error"], now),
        )
        c.commit()
        return {
            "alert_id": alert["id"],
            "email": alert["email"],
            "status": res["status"],
            "transport": res["transport"],
            "error": res["error"],
            "item_count": item_count,
            "subject": "[Test] " + subject,
            "preview_text": text_body,
            "status_as_of": as_of,
        }
    finally:
        c.close()


def run_digests(cadence="daily", dry_run=False, keys_db=None, fda_db=None, since=None, run_id=None):
    clean_cadence = validate_cadence(cadence)
    transport = "dry_run" if dry_run else None
    keys.expire_trials()   # complimentary Pro trials past their end date drop to Free and their alerts pause before any digest goes out
    rid = run_id or ("alerts-%s-%s" % (clean_cadence, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")))
    default_lookback_days = 1 if clean_cadence == "daily" else 7
    default_since = (datetime.now(timezone.utc) - timedelta(days=default_lookback_days)).isoformat()

    c = _db(keys_db)
    summary = {"run_id": rid, "cadence": clean_cadence, "dry_run": bool(dry_run), "processed": 0, "sent": 0, "dry_run_count": 0, "skipped_empty": 0, "failed": 0}
    try:
        rows = c.execute(
            "SELECT * FROM email_alerts WHERE active=1 AND cadence=? ORDER BY id ASC",
            (clean_cadence,),
        ).fetchall()
        for row in rows:
            summary["processed"] += 1
            alert = _row_to_dict(row)
            alert["unsubscribe_token"] = ensure_unsubscribe_token(c, alert["id"])
            eff_since = since or alert.get("last_sent_at") or default_since
            events, catalysts, state_rules, as_of = _query_digest_items(alert, fda_db=fda_db, since=eff_since)
            subject, text_body, html_body, item_count = render_digest(alert, events, catalysts, state_rules, as_of_date=as_of)
            now = _now()
            if item_count == 0:
                c.execute(
                    "INSERT INTO email_alert_deliveries (alert_id, run_id, cadence, status, item_count, subject, error, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (alert["id"], rid, clean_cadence, "skipped_empty", 0, subject, None, now),
                )
                summary["skipped_empty"] += 1
                continue

            res = send_email(alert["email"], subject, text_body, html_body, transport=transport, headers=unsubscribe_headers(alert["unsubscribe_token"]))
            st = res["status"]
            c.execute(
                "INSERT INTO email_alert_deliveries (alert_id, run_id, cadence, status, item_count, subject, error, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (alert["id"], rid, clean_cadence, st, item_count, subject, res["error"], now),
            )
            if st in ("sent", "dry_run"):
                c.execute("UPDATE email_alerts SET last_sent_at=?, consecutive_failures=0 WHERE id=?", (now, alert["id"]))
                if st == "sent":
                    summary["sent"] += 1
                else:
                    summary["dry_run_count"] += 1
            else:
                fails = int(row["consecutive_failures"]) + 1
                active = 0 if fails >= MAX_FAILURES else 1
                c.execute("UPDATE email_alerts SET consecutive_failures=?, active=? WHERE id=?", (fails, active, alert["id"]))
                summary["failed"] += 1
        c.commit()
    finally:
        c.close()
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run Label Clerk daily/weekly email change alerts.")
    ap.add_argument("--cadence", required=True, choices=list(VALID_CADENCES))
    ap.add_argument("--dry-run", action="store_true", help="render and log digests without sending email")
    ap.add_argument("--since", default=None, help="override ISO timestamp lookback for change_events")
    a = ap.parse_args(argv)
    res = run_digests(cadence=a.cadence, dry_run=a.dry_run, since=a.since)
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
