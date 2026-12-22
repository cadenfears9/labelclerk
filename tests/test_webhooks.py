"""Phase 2 paid webhooks tests: tier gating, quotas, SSRF guard, HMAC-SHA256 signing,
filtering, dispatch against a local mock receiver, failure auto-disable, test ping, and wording guardrails.
Run: python3 -m unittest discover -s tests -v   (own server on 127.0.0.1:8797)"""
import hashlib
import hmac
import json
import os
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["QUIET"] = "1"
# The public source repo ships without data/fda.db or the generated site; those tests skip there.
HAS_DATA = (ROOT / "data" / "fda.db").exists()
NEEDS_DATA = "data/fda.db is not present (public source repo ships without the built database)"

from fdaapi import billing, keys, server, store, webhooks
from fdaetl import ledger

BASE = ""


def call(method, path, body=None, headers=None):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class _MockReceiver:
    """In-process local HTTP server that records received webhook requests and returns configurable status codes."""

    def __init__(self):
        self.received = []
        self.status_code = 200
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n) if n else b""
                receiver.received.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "raw": raw,
                    "json": json.loads(raw.decode("utf-8")) if raw else None,
                })
                code = receiver.status_code
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                out = b'{"ok":true}' if 200 <= code < 300 else b'{"ok":false}'
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d/hook" % self.port

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestWebhookValidation(unittest.TestCase):
    def test_https_only_by_default(self):
        with self.assertRaises(ValueError):
            webhooks.validate_url("http://example.com/hook", allow_localhost=False)
        with self.assertRaises(ValueError):
            webhooks.validate_url("ftp://example.com/hook", allow_localhost=False)
        with self.assertRaises(ValueError):
            webhooks.validate_url("http://127.0.0.1:9999/hook", allow_localhost=False)

    def test_ssrf_blocks_loopback_private_link_local_metadata(self):
        bad_urls = [
            "https://127.0.0.1/hook",
            "https://localhost/hook",
            "https://[::1]/hook",
            "https://10.0.0.1/hook",
            "https://172.16.0.5/hook",
            "https://192.168.1.10/hook",
            "https://169.254.169.254/latest/meta-data/",
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://0.0.0.0/hook",
            "https://user:pass@8.8.8.8/hook",
            "https://foo.local/hook",
            "https://service.internal/hook",
        ]
        for u in bad_urls:
            with self.subTest(url=u):
                with self.assertRaises(ValueError):
                    webhooks.validate_url(u, allow_localhost=False)

    def test_ssrf_blocks_dns_resolving_to_private_ip(self):
        fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 443))]
        with mock.patch("socket.getaddrinfo", return_value=fake_info):
            with self.assertRaises(ValueError):
                webhooks.validate_url("https://rebind.example.com/hook", allow_localhost=False)

    def test_public_https_and_localhost_opt_in(self):
        self.assertEqual(webhooks.validate_url("https://8.8.8.8/hook", allow_localhost=False), "https://8.8.8.8/hook")
        self.assertEqual(webhooks.validate_url("http://127.0.0.1:8123/hook", allow_localhost=True), "http://127.0.0.1:8123/hook")

    def test_hmac_signature_helper(self):
        secret = "whsec_test_secret_123"
        body = b'{"event":"ping","ok":true}'
        sig = webhooks.sign_payload(secret, body)
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        self.assertEqual(sig, expected)
        self.assertTrue(webhooks.verify_signature(secret, body, sig))
        self.assertFalse(webhooks.verify_signature(secret, body + b" ", sig))
        self.assertFalse(webhooks.verify_signature("whsec_wrong", body, sig))
        self.assertFalse(webhooks.verify_signature(secret, body, "sha256=deadbeef"))


@unittest.skipUnless(HAS_DATA, NEEDS_DATA)
class TestWebhookAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.orig_keys_db = keys.KEYS_DB
        keys.KEYS_DB = ROOT / "data" / "keys_test_webhooks.db"
        if keys.KEYS_DB.exists():
            keys.KEYS_DB.unlink()
        cls.saved_env = {
            k: os.environ.get(k)
            for k in (
                "WEBHOOK_ALLOW_LOCALHOST",
                "BILLING_ENABLED",
                "STRIPE_WEBHOOK_SECRET",
                "STRIPE_PRICE_PRO_MONTH",
                "STRIPE_PRICE_TEAM_MONTH",
            )
        }
        os.environ["WEBHOOK_ALLOW_LOCALHOST"] = "1"
        os.environ["BILLING_ENABLED"] = "1"
        os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_test_billing"
        os.environ["STRIPE_PRICE_PRO_MONTH"] = "price_pro_m"
        os.environ["STRIPE_PRICE_TEAM_MONTH"] = "price_team_m"

        cls.free_key = keys.create("free", "test-free")
        cls.pro_key = keys.create("pro", "test-pro")
        cls.pro_key_2 = keys.create("pro", "test-pro-2")
        cls.team_key = keys.create("bulk", "test-team")

        cls.receiver = _MockReceiver()
        global BASE
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        BASE = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.receiver.close()
        if keys.KEYS_DB.exists():
            keys.KEYS_DB.unlink()
        keys.KEYS_DB = cls.orig_keys_db
        for k, v in cls.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def setUp(self):
        keys._minute.clear()
        self.receiver.received.clear()
        self.receiver.status_code = 200
        # Clean webhooks between tests
        c = webhooks._db()
        c.execute("DELETE FROM webhook_deliveries")
        c.execute("DELETE FROM webhooks")
        c.commit()
        c.close()

    def test_free_and_anon_blocked_403_with_upgrade_pointer(self):
        for hdrs in ({}, {"Authorization": "Bearer " + self.free_key}):
            s, _, b = call("GET", "/v1/webhooks", headers=hdrs)
            self.assertEqual(s, 403)
            j = json.loads(b)
            self.assertIn("/billing/plans/", j["error"])
            self.assertEqual(j.get("plans_url"), "/billing/plans/")

            s, _, b = call("POST", "/v1/webhooks", body={"url": self.receiver.url}, headers=hdrs)
            self.assertEqual(s, 403)
            self.assertIn("/billing/plans/", json.loads(b)["error"])

            s, _, b = call("DELETE", "/v1/webhooks/1", headers=hdrs)
            self.assertEqual(s, 403)

            s, _, b = call("POST", "/v1/webhooks/1/test", headers=hdrs)
            self.assertEqual(s, 403)

    def test_unknown_key_returns_401(self):
        s, _, _ = call("GET", "/v1/webhooks", headers={"X-API-Key": "fdi_not_a_real_key"})
        self.assertEqual(s, 401)

    def test_pro_crud_secret_once_and_ownership(self):
        hdr = {"Authorization": "Bearer " + self.pro_key}
        s, h, b = call(
            "POST",
            "/v1/webhooks",
            body={"url": self.receiver.url, "datasets": ["GRASNotices"], "cas": ["50-00-0"], "grn": ["GRN 001232"]},
            headers=hdr,
        )
        self.assertEqual(s, 201)
        self.assertEqual(h.get("Cache-Control"), "no-store")
        j = json.loads(b)
        wh = j["webhook"]
        self.assertTrue(wh["secret"].startswith("whsec_"))
        self.assertEqual(wh["datasets"], ["GRASNotices"])
        self.assertEqual(wh["cas"], ["50-00-0"])
        self.assertEqual(wh["grn"], ["1232"])
        wh_id = wh["id"]

        # GET lists webhook without exposing secret
        s, _, b = call("GET", "/v1/webhooks", headers=hdr)
        self.assertEqual(s, 200)
        listed = json.loads(b)["webhooks"]
        self.assertEqual(len(listed), 1)
        self.assertNotIn("secret", listed[0])
        self.assertEqual(listed[0]["id"], wh_id)

        # Another Pro key cannot delete or test this webhook
        other_hdr = {"Authorization": "Bearer " + self.pro_key_2}
        s, _, _ = call("DELETE", "/v1/webhooks/%d" % wh_id, headers=other_hdr)
        self.assertEqual(s, 404)
        s, _, _ = call("POST", "/v1/webhooks/%d/test" % wh_id, headers=other_hdr)
        self.assertEqual(s, 404)

        # Owner can send signed test ping
        s, _, b = call("POST", "/v1/webhooks/%d/test" % wh_id, headers=hdr)
        self.assertEqual(s, 200)
        res = json.loads(b)
        self.assertTrue(res["delivered"])
        self.assertEqual(res["status_code"], 200)
        self.assertEqual(len(self.receiver.received), 1)
        rec = self.receiver.received[0]
        self.assertEqual(rec["headers"]["x-labelclerk-event"], "ping")
        self.assertEqual(rec["headers"]["x-labelclerk-delivery"], res["delivery_id"])
        self.assertTrue(webhooks.verify_signature(wh["secret"], rec["raw"], rec["headers"]["x-labelclerk-signature"]))
        self.assertIn("Unofficial", rec["json"]["disclaimer"])

        # GET now includes last_delivery
        s, _, b = call("GET", "/v1/webhooks", headers=hdr)
        self.assertEqual(json.loads(b)["webhooks"][0]["last_delivery"]["status_code"], 200)

        # Owner can delete
        s, _, b = call("DELETE", "/v1/webhooks/%d" % wh_id, headers=hdr)
        self.assertEqual(s, 200)
        self.assertTrue(json.loads(b)["deleted"])
        s, _, b = call("GET", "/v1/webhooks", headers=hdr)
        self.assertEqual(json.loads(b)["webhooks"], [])

    def test_pro_and_team_quota_caps(self):
        pro_hdr = {"Authorization": "Bearer " + self.pro_key}
        for i in range(5):
            s, _, _ = call("POST", "/v1/webhooks", body={"url": self.receiver.url + "?n=%d" % i}, headers=pro_hdr)
            self.assertEqual(s, 201)
        # 6th fails with 403
        s, _, b = call("POST", "/v1/webhooks", body={"url": self.receiver.url + "?n=6"}, headers=pro_hdr)
        self.assertEqual(s, 403)
        self.assertIn("max 5", json.loads(b)["error"])

        team_hdr = {"Authorization": "Bearer " + self.team_key}
        for i in range(20):
            s, _, _ = call("POST", "/v1/webhooks", body={"url": self.receiver.url + "?t=%d" % i}, headers=team_hdr)
            self.assertEqual(s, 201)
        # 21st fails with 403
        s, _, b = call("POST", "/v1/webhooks", body={"url": self.receiver.url + "?t=21"}, headers=team_hdr)
        self.assertEqual(s, 403)
        self.assertIn("max 20", json.loads(b)["error"])

    def test_invalid_inputs_rejected_400(self):
        hdr = {"Authorization": "Bearer " + self.pro_key}
        # Unknown field
        s, _, _ = call("POST", "/v1/webhooks", body={"url": self.receiver.url, "bogus": 1}, headers=hdr)
        self.assertEqual(s, 400)
        # Unknown dataset
        s, _, _ = call("POST", "/v1/webhooks", body={"url": self.receiver.url, "datasets": ["NotADataset"]}, headers=hdr)
        self.assertEqual(s, 400)
        # Invalid GRN
        s, _, _ = call("POST", "/v1/webhooks", body={"url": self.receiver.url, "grn": ["abc"]}, headers=hdr)
        self.assertEqual(s, 400)


class TestWebhookDispatchAndFailures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fda_db = Path(self.tmp.name) / "fda.db"
        self.keys_db = Path(self.tmp.name) / "keys.db"
        self.receiver = _MockReceiver()

        # Build minimal fda.db with change_events
        fc = sqlite3.connect(self.fda_db)
        ledger.ensure_schema(fc)
        rows = [
            ("run1", "substance", "GRASNotices:1232", "GRASNotices", "50-00-0", "1232", "changed", "status", "Pending", "FDA has no questions", "2026-12-21T10:00:00Z", "https://fda.gov/grn1232", "2026-12-20"),
            ("run1", "letter", "1232:https://fda.gov/l.pdf", "GRASNotices", "50-00-0", "1232", "added", None, None, "no questions", "2026-12-21T10:00:00Z", "https://fda.gov/l.pdf", "2026-12-20"),
            ("run1", "substance", "ColorAdditives:99", "ColorAdditives", "7732-18-5", None, "added", None, None, "Water", "2026-12-21T10:00:00Z", "https://fda.gov/fa99", "2026-12-20"),
        ]
        fc.executemany(
            "INSERT INTO change_events (run_id, entity_type, entity_id, dataset, cas, grn, change, field, old_val, new_val, detected_at, source_url, as_of_date) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        fc.commit()
        fc.close()

    def tearDown(self):
        self.receiver.close()
        self.tmp.cleanup()

    def _make_hook(self, key_hash, path_suffix="", datasets=None, cas=None, grn=None):
        wh = webhooks.create_webhook(
            key_hash,
            "pro",
            self.receiver.url + path_suffix,
            datasets=datasets,
            cas=cas,
            grn=grn,
            allow_localhost=True,
            keys_db=self.keys_db,
            fda_db=None,  # starts at 0 if we reset below
        )
        # Reset last_event_id to 0 so our seeded events are pending
        kc = webhooks._db(self.keys_db)
        kc.execute("UPDATE webhooks SET last_event_id=0 WHERE id=?", (wh["id"],))
        kc.commit()
        kc.close()
        return wh

    @unittest.skipUnless(HAS_DATA, NEEDS_DATA)   # dataset filter validation reads the dataset list from fda.db
    def test_filtering_signing_and_idempotency(self):
        h_all = self._make_hook("kh_all", "?w=all")
        h_ds = self._make_hook("kh_ds", "?w=ds", datasets=["ColorAdditives"])
        h_cas = self._make_hook("kh_cas", "?w=cas", cas=["50-00-0"])
        h_grn = self._make_hook("kh_grn", "?w=grn", grn=["GRN 001232"])
        h_miss = self._make_hook("kh_miss", "?w=miss", cas=["99999-99-9"])

        res = webhooks.dispatch_pending(fda_db=self.fda_db, keys_db=self.keys_db, allow_localhost=True)
        self.assertEqual(res["checked"], 5)
        self.assertEqual(res["delivered"], 4)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(res["failed"], 0)

        by_path = {r["path"]: r for r in self.receiver.received}
        self.assertEqual(by_path["/hook?w=all"]["json"]["count"], 3)
        self.assertEqual(by_path["/hook?w=ds"]["json"]["count"], 1)
        self.assertEqual(by_path["/hook?w=ds"]["json"]["changes"][0]["dataset"], "ColorAdditives")
        self.assertEqual(by_path["/hook?w=cas"]["json"]["count"], 2)
        self.assertEqual(by_path["/hook?w=grn"]["json"]["count"], 2)
        self.assertNotIn("/hook?w=miss", by_path)

        # Verify HMAC signatures on all 4 deliveries
        for wh, suf in ((h_all, "/hook?w=all"), (h_ds, "/hook?w=ds"), (h_cas, "/hook?w=cas"), (h_grn, "/hook?w=grn")):
            rec = by_path[suf]
            self.assertEqual(rec["headers"]["x-labelclerk-event"], "changes")
            self.assertTrue(webhooks.verify_signature(wh["secret"], rec["raw"], rec["headers"]["x-labelclerk-signature"]))
            self.assertIn("Unofficial", rec["json"]["disclaimer"])

        # Second dispatch delivers nothing (cursor advanced)
        self.receiver.received.clear()
        res2 = webhooks.dispatch_pending(fda_db=self.fda_db, keys_db=self.keys_db, allow_localhost=True)
        self.assertEqual(res2["delivered"], 0)
        self.assertEqual(len(self.receiver.received), 0)

    def test_failure_counting_and_auto_disable(self):
        wh = self._make_hook("kh_fail", "?w=fail")
        self.receiver.status_code = 500
        for i in range(1, 6):
            res = webhooks.dispatch_pending(fda_db=self.fda_db, keys_db=self.keys_db, max_failures=5, allow_localhost=True)
            self.assertEqual(res["failed"], 1)
            listed = webhooks.list_webhooks("kh_fail", keys_db=self.keys_db)
            self.assertEqual(listed[0]["failure_count"], i)
            self.assertEqual(listed[0]["last_event_id"], 0)
            if i < 5:
                self.assertTrue(listed[0]["active"])
                self.assertEqual(res["disabled"], 0)
            else:
                self.assertFalse(listed[0]["active"])
                self.assertEqual(res["disabled"], 1)

        # Once disabled, further dispatches skip it
        self.receiver.received.clear()
        res_after = webhooks.dispatch_pending(fda_db=self.fda_db, keys_db=self.keys_db, max_failures=5, allow_localhost=True)
        self.assertEqual(res_after["checked"], 0)
        self.assertEqual(len(self.receiver.received), 0)

    def test_billing_downgrade_pauses_webhooks(self):
        orig = keys.KEYS_DB
        try:
            keys.KEYS_DB = self.keys_db
            k = keys.create("pro", "sub-test")
            kh = keys.h(k)
            webhooks.create_webhook(kh, "pro", self.receiver.url, allow_localhost=True, keys_db=self.keys_db)
            self.assertTrue(webhooks.list_webhooks(kh, keys_db=self.keys_db)[0]["active"])

            c = billing._db()
            billing._downgrade(c, kh)
            c.commit()
            c.close()

            self.assertFalse(webhooks.list_webhooks(kh, keys_db=self.keys_db)[0]["active"])
        finally:
            keys.KEYS_DB = orig


class TestWordingGuardrails(unittest.TestCase):
    BANNED_RE = re.compile(r"\b(compliant|verified|certified|claude|anthropic)\b", re.I)

    def test_no_banned_words_in_webhook_docs_openapi_and_pages(self):
        targets = {"openapi": json.dumps(server.openapi())}
        for rel in ("index.html", "docs/index.html", "changes/index.html"):
            p = ROOT / "site" / "public" / rel
            if p.exists():   # generated pages are not part of the public source repo
                targets[rel] = p.read_text(encoding="utf-8")
        for rel in ("fdaapi/webhooks.py", "README.md"):
            targets[rel] = (ROOT / rel).read_text(encoding="utf-8")
        for name, text in targets.items():
            m = self.BANNED_RE.search(text)
            self.assertIsNone(m, "Banned word %r found in %s" % (m.group(0) if m else None, name))


if __name__ == "__main__":
    unittest.main()
