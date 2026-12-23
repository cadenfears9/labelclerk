"""Tests for paid-tier daily/weekly email change alerts: CRUD, Pro/Team gating, caps, downgrade pause, digest rendering, dry-run delivery, CLI, and wording guardrails."""
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from fdaapi import alerts, billing, keys, server, store

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_WORDS = re.compile(r"\b(compliant|verified|certified|claude|anthropic)\b", re.IGNORECASE)


def _req(base, path, method="GET", body=None, key=None):
    hdr = {}
    if key:
        hdr["Authorization"] = "Bearer " + key
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdr["Content-Type"] = "application/json"
    r = urllib.request.Request(base + path, data=data, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


class TestEmailAlerts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_keys_db = keys.KEYS_DB
        keys.KEYS_DB = Path(self.tmp.name) / "keys.db"
        self.free_key = keys.create("free", label="free-test")
        self.pro_key = keys.create("pro", label="pro-test")
        self.team_key = keys.create("bulk", label="team-test")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        keys.KEYS_DB = self._orig_keys_db
        self.tmp.cleanup()

    def test_plan_gating_blocks_anon_and_free(self):
        for k in (None, self.free_key):
            code, d = _req(self.base, "/v1/alerts", key=k)
            self.assertEqual(code, 403)
            self.assertEqual(d.get("plans_url"), "/billing/plans/")

            code, d = _req(self.base, "/v1/alerts", method="POST", body={"email": "a@example.com", "cadence": "daily"}, key=k)
            self.assertEqual(code, 403)
            self.assertIn("/billing/plans/", d.get("error", ""))

            code, _ = _req(self.base, "/v1/alerts/1", method="DELETE", key=k)
            self.assertEqual(code, 403)

            code, _ = _req(self.base, "/v1/alerts/1/test", method="POST", key=k)
            self.assertEqual(code, 403)

    def test_pro_crud_validation_test_and_cap(self):
        # Validation errors
        code, _ = _req(self.base, "/v1/alerts", method="POST", body={"email": "not-an-email", "cadence": "daily"}, key=self.pro_key)
        self.assertEqual(code, 400)
        code, _ = _req(self.base, "/v1/alerts", method="POST", body={"email": "qa@example.com", "cadence": "hourly"}, key=self.pro_key)
        self.assertEqual(code, 400)
        code, _ = _req(self.base, "/v1/alerts", method="POST", body={"email": "qa@example.com", "unknown": 1}, key=self.pro_key)
        self.assertEqual(code, 400)

        # Create 5 alerts (Pro cap)
        created_ids = []
        for i in range(5):
            code, d = _req(
                self.base,
                "/v1/alerts",
                method="POST",
                body={
                    "email": "reg%d@example.com" % i,
                    "cadence": "daily" if i % 2 == 0 else "weekly",
                    "datasets": ["GRASNotices"],
                    "cas_numbers": ["16423-68-0"],
                    "states": ["CA"],
                    "include_catalysts": True,
                },
                key=self.pro_key,
            )
            self.assertEqual(code, 201)
            created_ids.append(d["alert"]["id"])

        # 6th fails with 403
        code, d6 = _req(self.base, "/v1/alerts", method="POST", body={"email": "extra@example.com", "cadence": "weekly"}, key=self.pro_key)
        self.assertEqual(code, 403)
        self.assertIn("5", d6["error"])

        # Test alert preview + dry-run delivery logging
        aid = created_ids[0]
        code, res = _req(self.base, "/v1/alerts/%d/test" % aid, method="POST", key=self.pro_key)
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "dry_run")
        self.assertGreater(res["item_count"], 0)
        self.assertIn("Status as of", res["preview_text"])
        self.assertIn(".gov", res["preview_text"])
        self.assertIsNone(FORBIDDEN_WORDS.search(res["preview_text"]))

        # List alerts includes recent delivery
        code, lst = _req(self.base, "/v1/alerts", key=self.pro_key)
        self.assertEqual(code, 200)
        self.assertEqual(lst["limit"], 5)
        self.assertEqual(len(lst["alerts"]), 5)
        by_id = {a["id"]: a for a in lst["alerts"]}
        self.assertEqual(len(by_id[aid]["recent_deliveries"]), 1)
        self.assertEqual(by_id[aid]["recent_deliveries"][0]["status"], "dry_run")

        # Delete
        code, ddel = _req(self.base, "/v1/alerts/%d" % aid, method="DELETE", key=self.pro_key)
        self.assertEqual(code, 200)
        self.assertTrue(ddel["deleted"])

        code, _ = _req(self.base, "/v1/alerts/%d" % aid, method="DELETE", key=self.pro_key)
        self.assertEqual(code, 404)

    def test_team_cap_is_20(self):
        for i in range(20):
            code, _ = _req(self.base, "/v1/alerts", method="POST", body={"email": "t%d@example.com" % i, "cadence": "weekly"}, key=self.team_key)
            self.assertEqual(code, 201)
        code, d21 = _req(self.base, "/v1/alerts", method="POST", body={"email": "t21@example.com", "cadence": "weekly"}, key=self.team_key)
        self.assertEqual(code, 403)
        self.assertIn("20", d21["error"])

    def test_downgrade_pauses_email_alerts(self):
        code, d = _req(self.base, "/v1/alerts", method="POST", body={"email": "pause@example.com", "cadence": "daily"}, key=self.pro_key)
        self.assertEqual(code, 201)
        kh = keys.h(self.pro_key)
        c = keys._db()
        try:
            billing._downgrade(c, kh)
            c.commit()
        finally:
            c.close()
        listed = alerts.list_alerts(kh)
        self.assertEqual(len(listed), 1)
        self.assertFalse(listed[0]["active"])

    def test_digest_runner_with_change_events_and_cli(self):
        # Create a temp copy of fda.db? Or insert a synthetic change_events DB to test real change_events + catalysts
        tmp_fda = Path(self.tmp.name) / "fda_test.db"
        conn = sqlite3.connect(tmp_fda)
        conn.executescript(
            "CREATE TABLE build_info (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO build_info VALUES ('built_at', '2026-12-22T00:00:00Z');"
            "INSERT INTO build_info VALUES ('state_laws_status_as_of', '2026-12-22');"
            "CREATE TABLE change_events (event_id INTEGER PRIMARY KEY, run_id TEXT, entity_type TEXT, entity_id TEXT, dataset TEXT, cas TEXT, grn TEXT, change TEXT, field TEXT, old_val TEXT, new_val TEXT, detected_at TEXT, source_url TEXT, as_of_date TEXT);"
            "INSERT INTO change_events VALUES (1, 'r1', 'substance', 'GRASNotices:1232', 'GRASNotices', '16423-68-0', '1232', 'changed', 'status', 'Pending', 'FDA has no questions', '2026-12-22T12:00:00+00:00', 'https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=GRASNotices&id=1232', '2026-12-22');"
            "CREATE TABLE regulatory_catalysts (id TEXT PRIMARY KEY, catalyst_date TEXT, jurisdiction TEXT, title TEXT, citation TEXT, affected_substances_json TEXT, source_url TEXT, status_as_of TEXT, summary TEXT);"
            "INSERT INTO regulatory_catalysts VALUES ('ca-ab418', '2027-01-01', 'California', 'CA AB 418 effective date', 'AB 418', '[{\"name\":\"FD&C Red No. 3\",\"cas_number\":\"16423-68-0\"}]', 'https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id=202320240AB418', '2026-12-22', 'Prohibits Red No. 3 in CA foods.');"
            "CREATE TABLE state_additive_rules (id TEXT PRIMARY KEY, jurisdiction TEXT, state_code TEXT, bill_or_citation TEXT, title TEXT, status TEXT, effective_date TEXT, scope TEXT, substance_name TEXT, cas_number TEXT, matched_substance_id TEXT, source_url TEXT, status_as_of TEXT, summary TEXT);"
            "INSERT INTO state_additive_rules VALUES ('ca-ab418-red3', 'California', 'CA', 'AB 418', 'California Food Safety Act', 'Enacted', '2027-01-01', 'General food', 'FD&C Red No. 3', '16423-68-0', 'FoodSubstances:FDCREDNO3', 'https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id=202320240AB418', '2026-12-22', 'Prohibits Red No. 3.');"
        )
        conn.commit()
        conn.close()

        kh = keys.h(self.pro_key)
        a_hit = alerts.create_alert(kh, "pro", "hit@example.com", cadence="daily", datasets=["GRASNotices"], cas_numbers=["16423-68-0"], states=["CA"], include_catalysts=True)
        a_empty = alerts.create_alert(kh, "pro", "empty@example.com", cadence="daily", datasets=["SCOGS"], cas_numbers=["99999-99-9"], include_catalysts=False)

        summary = alerts.run_digests(cadence="daily", dry_run=True, fda_db=tmp_fda, since="2026-12-21T00:00:00+00:00")
        self.assertEqual(summary["processed"], 2)
        self.assertEqual(summary["dry_run_count"], 1)
        self.assertEqual(summary["skipped_empty"], 1)
        self.assertEqual(summary["failed"], 0)

        # Render digest directly and verify wording guardrails on both text and HTML
        subj, txt, htm, cnt = alerts.render_digest(
            a_hit,
            [{"entity_id": "GRASNotices:1232", "dataset": "GRASNotices", "change": "changed", "field": "status", "old_val": "Pending", "new_val": "FDA has no questions", "source_url": "https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=GRASNotices&id=1232"}],
            [{"catalyst_date": "2027-01-01", "jurisdiction": "California", "title": "CA AB 418", "citation": "AB 418", "status_as_of": "2026-12-22", "source_url": "https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id=202320240AB418"}],
            [{"jurisdiction": "California", "bill_or_citation": "AB 418", "substance_name": "FD&C Red No. 3", "cas_number": "16423-68-0", "effective_date": "2027-01-01", "status": "Enacted", "status_as_of": "2026-12-22", "source_url": "https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id=202320240AB418"}],
            as_of_date="2026-12-22",
        )
        self.assertEqual(cnt, 3)
        for blob in (subj, txt, htm):
            self.assertIsNone(FORBIDDEN_WORDS.search(blob), "Forbidden word found in digest")
            self.assertIn("2026-12-22", blob)

        # CLI runner via run_pipeline.py
        env = dict(os.environ)
        env["KEYS_DB"] = str(keys.KEYS_DB)
        proc = subprocess.run(
            [sys.executable, "run_pipeline.py", "alerts", "--cadence", "daily", "--dry-run"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("alerts:", proc.stdout)
        self.assertIn('"dry_run": true', proc.stdout)


if __name__ == "__main__":
    unittest.main()
