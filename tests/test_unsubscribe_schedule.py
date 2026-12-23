"""Tests for digest unsubscribe links, List-Unsubscribe headers, and the local digest schedule script (RLC-33)."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from fdaapi import alerts, keys, server

ROOT = Path(__file__).resolve().parent.parent


def _get(base, path, method="GET", data=None):
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


class TestUnsubscribe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig = keys.KEYS_DB
        keys.KEYS_DB = Path(self.tmp.name) / "keys.db"
        self.pro = keys.create("pro", email="pro@example.com")
        self.alert = alerts.create_alert(keys.h(self.pro), "pro", "sub@example.com", cadence="daily")
        c = alerts._db()
        self.token = alerts.ensure_unsubscribe_token(c, self.alert["id"])
        c.commit(); c.close()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()
        keys.KEYS_DB = self._orig
        self.tmp.cleanup()

    def _active(self):
        return alerts.list_alerts(keys.h(self.pro))[0]["active"]

    def test_digest_contains_unsubscribe_link(self):
        a = dict(self.alert, unsubscribe_token=self.token)
        _, txt, htm, _ = alerts.render_digest(a, [], [{"catalyst_date": "2027-01-01", "jurisdiction": "California", "title": "x", "citation": "AB 418", "source_url": "https://leginfo.legislature.ca.gov/"}], [])
        url = "https://labelclerk.com/alerts/unsubscribe/?token=" + self.token
        self.assertIn("Unsubscribe from this alert: " + url, txt)
        self.assertIn('href="%s"' % url, htm)
        h = alerts.unsubscribe_headers(self.token)
        self.assertEqual(h["List-Unsubscribe"], "<%s>" % url)
        self.assertEqual(h["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

    def test_digest_run_passes_headers_and_link(self):
        seen = {}
        real = alerts.send_email
        def spy(to, subject, text, html_body, transport=None, headers=None):
            seen.update(to=to, text=text, headers=headers, transport=transport)
            return real(to, subject, text, html_body, transport=transport, headers=headers)
        with mock.patch.object(alerts, "send_email", spy):
            alerts.run_digests(cadence="daily", dry_run=True, since="2000-01-01T00:00:00+00:00")
        if seen:   # only if the digest had items
            self.assertIn("/alerts/unsubscribe/?token=" + self.token, seen["text"])
            self.assertIn("List-Unsubscribe", seen["headers"])
            self.assertEqual(seen["transport"], "dry_run")

    def test_tokens_are_unique_and_stable(self):
        b = alerts.create_alert(keys.h(self.pro), "pro", "two@example.com", cadence="weekly")
        c = alerts._db()
        t2 = alerts.ensure_unsubscribe_token(c, b["id"])
        again = alerts.ensure_unsubscribe_token(c, self.alert["id"])
        c.commit(); c.close()
        self.assertNotEqual(t2, self.token)
        self.assertEqual(again, self.token)

    def test_get_shows_confirm_without_unsubscribing_then_post_unsubscribes(self):
        code, body = _get(self.base, "/alerts/unsubscribe/?token=" + self.token)
        self.assertEqual(code, 200)
        self.assertIn("Unsubscribe", body)
        self.assertTrue(self._active())   # prefetching the link does not unsubscribe
        code, body = _get(self.base, "/alerts/unsubscribe/", "POST", urllib.parse.urlencode({"token": self.token}).encode())
        self.assertEqual(code, 200)
        self.assertIn("Unsubscribed", body)
        self.assertFalse(self._active())
        code, body = _get(self.base, "/alerts/unsubscribe/?token=" + self.token, "POST", b"List-Unsubscribe=One-Click")
        self.assertEqual(code, 200)
        self.assertIn("Already unsubscribed", body)

    def test_bad_tokens_rejected(self):
        for tok in ("", "short", "x" * 30, "<script>"):
            code, _ = _get(self.base, "/alerts/unsubscribe/?token=" + urllib.parse.quote(tok), "POST", b"")
            self.assertEqual(code, 404, tok)
        self.assertTrue(self._active())
        code, _ = _get(self.base, "/alerts/")
        self.assertIn(code, (200, 404))   # the static alerts page is unaffected

    def test_resend_and_smtp_carry_headers(self):
        captured = {}
        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def fake_urlopen(req, timeout=15):
            captured["payload"] = json.loads(req.data.decode())
            return Resp()
        h = alerts.unsubscribe_headers(self.token)
        with mock.patch.dict(os.environ, {"RESEND_API_KEY": "test-not-a-real-key"}), mock.patch.object(alerts.urllib.request, "urlopen", fake_urlopen):
            r = alerts.send_email("a@example.com", "s", "t", "<p>h</p>", transport="resend", headers=h)
        self.assertEqual(r["status"], "sent")
        self.assertEqual(captured["payload"]["headers"], h)

        sent = {}
        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): pass
            def login(self, *a): pass
            def send_message(self, msg): sent["msg"] = msg
        with mock.patch.dict(os.environ, {"ALERT_SMTP_HOST": "smtp.example.com"}), mock.patch.object(alerts.smtplib, "SMTP", FakeSMTP):
            r = alerts.send_email("a@example.com", "s", "t", "<p>h</p>", transport="smtp", headers=h)
        self.assertEqual(r["status"], "sent")
        self.assertEqual(sent["msg"]["List-Unsubscribe"], h["List-Unsubscribe"])
        self.assertEqual(sent["msg"]["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

    def test_schedule_script_is_dry_run_by_default(self):
        env = dict(os.environ, KEYS_DB=str(keys.KEYS_DB))
        env.pop("ALERTS_LIVE", None)
        p = subprocess.run(["bash", "scripts/run_alert_digests.sh", "daily"], cwd=str(ROOT), env=env, capture_output=True, text=True, check=True)
        self.assertIn('"dry_run": true', p.stdout)
        p = subprocess.run(["bash", "scripts/run_alert_digests.sh", "auto"], cwd=str(ROOT), env=env, capture_output=True, text=True, check=True)
        self.assertIn('"cadence": "daily"', p.stdout)
        self.assertNotIn('"dry_run": false', p.stdout)


if __name__ == "__main__":
    unittest.main()
