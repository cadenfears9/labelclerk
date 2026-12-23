"""Tests for operator-issued complimentary 14-day Pro trial keys (RLC-33)."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from fdaapi import alerts, keys, server

ROOT = Path(__file__).resolve().parent.parent
DAY = 86400


class TestProTrials(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig = keys.KEYS_DB
        keys.KEYS_DB = Path(self.tmp.name) / "keys.db"

    def tearDown(self):
        keys.KEYS_DB = self._orig
        self.tmp.cleanup()

    def _tier_row(self, key):
        c = keys._db()
        r = c.execute("SELECT tier, active, trial_expires_at FROM api_keys WHERE key_hash=?", (keys.h(key),)).fetchone()
        c.close()
        return r

    def test_trial_is_pro_then_expires_to_free_on_use(self):
        k, exp = keys.create_trial("prospect@example.com")
        self.assertEqual(keys.lookup(k), "pro")
        ok, info = keys.check(k, "1.2.3.4")
        self.assertTrue(ok)
        self.assertEqual(info["tier"], "pro")
        self.assertEqual(info["limit"], 10000)
        # move the end date into the past
        c = keys._db()
        c.execute("UPDATE api_keys SET trial_expires_at=? WHERE key_hash=?", (keys._iso(time.time() - 60), keys.h(k)))
        c.commit(); c.close()
        self.assertEqual(keys.lookup(k), "free")
        tier, active, texp = self._tier_row(k)
        self.assertEqual((tier, active, texp), ("free", 1, None))
        ok, info = keys.check(k, "1.2.3.4")
        self.assertEqual(info["limit"], 1000)

    def test_trial_lasts_14_days_by_default(self):
        now = time.time()
        k, exp = keys.create_trial("p2@example.com", now=now)
        from datetime import datetime
        self.assertAlmostEqual(datetime.fromisoformat(exp).timestamp() - now, 14 * DAY, delta=2)
        with self.assertRaises(ValueError):
            keys.create_trial("p3@example.com", days=0)
        with self.assertRaises(ValueError):
            keys.create_trial("p3@example.com", days=365)
        with self.assertRaises(ValueError):
            keys.create_trial("not-an-email")

    def test_sweep_expires_unused_trials_and_pauses_alerts(self):
        k, _ = keys.create_trial("swept@example.com")
        fresh, _ = keys.create_trial("fresh@example.com")
        a = alerts.create_alert(keys.h(k), "pro", "swept@example.com", cadence="daily")
        c = keys._db()
        c.execute("UPDATE api_keys SET trial_expires_at=? WHERE key_hash=?", (keys._iso(time.time() - 5), keys.h(k)))
        c.commit(); c.close()
        res = keys.expire_trials()
        self.assertEqual(res, {"checked": 1, "to_free": 1, "switched_off": 0})
        self.assertEqual(self._tier_row(k)[0], "free")
        self.assertEqual(self._tier_row(fresh)[0], "pro")
        self.assertFalse(alerts.list_alerts(keys.h(k))[0]["active"])
        self.assertEqual(keys.expire_trials()["checked"], 0)   # idempotent

    def test_digest_run_sweeps_expired_trials(self):
        k, _ = keys.create_trial("digest@example.com")
        alerts.create_alert(keys.h(k), "pro", "digest@example.com", cadence="daily")
        c = keys._db()
        c.execute("UPDATE api_keys SET trial_expires_at=? WHERE key_hash=?", (keys._iso(time.time() - 5), keys.h(k)))
        c.commit(); c.close()
        s = alerts.run_digests(cadence="daily", dry_run=True)
        self.assertEqual(s["processed"], 0)
        self.assertEqual(self._tier_row(k)[0], "free")

    def test_expired_trial_switched_off_if_email_already_has_free_key(self):
        keys.create("free", email="dup@example.com")
        k, _ = keys.create_trial("dup@example.com")
        c = keys._db()
        c.execute("UPDATE api_keys SET trial_expires_at=? WHERE key_hash=?", (keys._iso(time.time() - 5), keys.h(k)))
        c.commit(); c.close()
        self.assertIsNone(keys.lookup(k))
        self.assertEqual(self._tier_row(k)[1], 0)

    def test_paid_and_free_keys_unaffected_and_old_db_migrates(self):
        # simulate a database created before trials existed
        old = Path(self.tmp.name) / "old.db"
        c = sqlite3.connect(old)
        c.executescript("CREATE TABLE api_keys (key_hash TEXT PRIMARY KEY, prefix TEXT, tier TEXT, label TEXT, created_at TEXT, active INTEGER DEFAULT 1, email TEXT);"
                        "CREATE TABLE usage (subject TEXT, period TEXT, calls INTEGER, PRIMARY KEY (subject, period));")
        c.commit(); c.close()
        keys.KEYS_DB = old
        pro = keys.create("pro", email="paid@example.com")
        free = keys.create("free", email="f@example.com")
        self.assertEqual(keys.lookup(pro), "pro")
        self.assertEqual(keys.lookup(free), "free")
        self.assertIsNone(self._tier_row(pro)[2])
        self.assertEqual(keys.expire_trials()["checked"], 0)
        self.assertEqual(keys.lookup(pro), "pro")

    def test_cli_trial_and_no_http_route_mints_pro(self):
        env = dict(os.environ, KEYS_DB=str(keys.KEYS_DB))
        out = subprocess.run([sys.executable, "-m", "fdaapi.keys", "trial", "--email", "cli@example.com"], cwd=str(ROOT), env=env, capture_output=True, text=True, check=True)
        d = json.loads(out.stdout)
        self.assertEqual(d["tier"], "pro")
        self.assertEqual(keys.lookup(d["api_key"]), "pro")
        lst = subprocess.run([sys.executable, "-m", "fdaapi.keys", "trials"], cwd=str(ROOT), env=env, capture_output=True, text=True, check=True)
        self.assertIn("cli@example.com", lst.stdout)
        self.assertNotIn(d["api_key"], lst.stdout)
        # no public endpoint can mint a trial/Pro key
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            for path in ("/api/keys/trial", "/api/keys/pro", "/api/trial", "/api/keys/free?trial=1"):
                req = urllib.request.Request(base + path, data=json.dumps({"email": "x@example.com", "agree": True, "tier": "pro"}).encode(), headers={"Content-Type": "application/json"}, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        code, body = r.status, r.read().decode()
                except urllib.error.HTTPError as e:
                    code, body = e.code, e.read().decode()
                if path.startswith("/api/keys/free"):
                    self.assertEqual(code, 200)
                    k = json.loads(body)["key"]
                    self.assertEqual(keys.lookup(k), "free")   # the free-key form cannot be talked into Pro
                else:
                    self.assertIn(code, (404, 405))
        finally:
            srv.shutdown(); srv.server_close()


if __name__ == "__main__":
    unittest.main()
