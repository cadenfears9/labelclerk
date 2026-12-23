"""Tests for US state food-additive laws, Jan 2027 catalysts, substance cross-links, MCP tools, static pages, and wording guardrails."""
import json
import re
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import tempfile
from fdaapi import keys, server, store

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_WORDS = re.compile(r"\b(compliant|verified|certified|claude|anthropic)\b", re.IGNORECASE)


def _req(base, path, method="GET", body=None, headers=None):
    hdr = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdr.setdefault("Content-Type", "application/json")
    r = urllib.request.Request(base + path, data=data, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return e.code, raw


class TestStateLawsAndCatalysts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls._orig_keys_db = keys.KEYS_DB
        keys.KEYS_DB = Path(cls.tmp.name) / "keys.db"
        keys._minute.clear()
        cls.api_key = keys.create("pro", label="state-laws-test")
        cls.hdr = {"Authorization": "Bearer " + cls.api_key}
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        cls.t = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        keys.KEYS_DB = cls._orig_keys_db
        keys._minute.clear()
        cls.tmp.cleanup()

    def test_state_laws_endpoint_and_filters(self):
        code, raw = _req(self.base, "/v1/state-laws", headers=self.hdr)
        self.assertEqual(code, 200)
        d = json.loads(raw)
        self.assertGreaterEqual(d["total"], 40)
        self.assertEqual(d["status_as_of"], "2026-12-22")
        self.assertIn("disclaimer", d)
        for row in d["results"]:
            self.assertEqual(row["status_as_of"], "2026-12-22")
            u = urlparse(row["source_url"])
            self.assertEqual(u.scheme, "https")
            self.assertTrue(u.hostname.endswith(".gov"), "Expected .gov source URL, got: %s" % row["source_url"])
            self.assertTrue(row["matched_substance_id"], "Expected matched_substance_id for %s" % row["id"])

        code, raw = _req(self.base, "/v1/state-laws?state=CA&effective_before=2027-01-31", headers=self.hdr)
        self.assertEqual(code, 200)
        d_ca = json.loads(raw)
        self.assertEqual(d_ca["total"], 4)
        cas_set = {r["cas_number"] for r in d_ca["results"]}
        self.assertEqual(cas_set, {"16423-68-0", "8016-94-2", "7758-01-2", "94-13-3"})

        code, raw = _req(self.base, "/v1/state-laws?cas=16423-68-0", headers=self.hdr)
        self.assertEqual(code, 200)
        d_red3 = json.loads(raw)
        self.assertGreaterEqual(d_red3["total"], 5)

        code, _ = _req(self.base, "/v1/state-laws?bogus=1", headers=self.hdr)
        self.assertEqual(code, 400)

        code, _ = _req(self.base, "/v1/state-laws?effective_before=not-a-date", headers=self.hdr)
        self.assertEqual(code, 400)

    def test_catalysts_endpoint(self):
        code, raw = _req(self.base, "/v1/catalysts", headers=self.hdr)
        self.assertEqual(code, 200)
        d = json.loads(raw)
        dates = {r["catalyst_date"] for r in d["results"]}
        self.assertIn("2027-01-01", dates)
        self.assertIn("2027-01-08", dates)
        self.assertIn("2027-01-15", dates)
        for row in d["results"]:
            self.assertEqual(row["status_as_of"], "2026-12-22")
            u = urlparse(row["source_url"])
            self.assertEqual(u.scheme, "https")
            self.assertTrue(u.hostname.endswith(".gov"), "Expected .gov URL, got: %s" % row["source_url"])

        code, raw = _req(self.base, "/v1/catalysts?jurisdiction=Federal&date_from=2027-01-01&date_to=2027-01-31", headers=self.hdr)
        self.assertEqual(code, 200)
        d_fed = json.loads(raw)
        self.assertEqual(d_fed["total"], 2)

    def test_substance_cross_linking(self):
        code, raw = _req(self.base, "/v1/substances/16423-68-0", headers=self.hdr)
        self.assertEqual(code, 200)
        d = json.loads(raw)
        self.assertEqual(d["cas_number"], "16423-68-0")
        self.assertGreaterEqual(len(d["state_rules"]), 5)

        code, raw = _req(self.base, "/v1/records/FoodSubstances/FDCREDNO3", headers=self.hdr)
        self.assertEqual(code, 200)
        d_rec = json.loads(raw)
        self.assertGreaterEqual(len(d_rec["state_rules"]), 5)

        code, raw = _req(self.base, "/v1/substances/FoodSubstances:FDCREDNO3", headers=self.hdr)
        self.assertEqual(code, 200)
        d_id = json.loads(raw)
        self.assertGreaterEqual(len(d_id["state_rules"]), 5)

    def test_mcp_state_laws_and_catalysts_tools(self):
        code, raw = _req(self.base, "/mcp", method="POST", headers=self.hdr, body={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_state_laws", "arguments": {"state": "CA", "cas": "16423-68-0"}},
        })
        self.assertEqual(code, 200)
        res = json.loads(raw)
        payload = json.loads(res["result"]["content"][0]["text"])
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["results"][0]["effective_date"], "2027-01-01")

        code, raw = _req(self.base, "/mcp", method="POST", headers=self.hdr, body={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "upcoming_catalysts", "arguments": {"date_from": "2027-01-01", "date_to": "2027-01-31"}},
        })
        self.assertEqual(code, 200)
        res2 = json.loads(raw)
        payload2 = json.loads(res2["result"]["content"][0]["text"])
        self.assertEqual(payload2["total"], 3)

    def test_static_pages_sitemap_and_wording_guardrails(self):
        for pth in ("/state-laws/", "/alerts/", "/substance/cas/16423-68-0/"):
            code, html = _req(self.base, pth)
            self.assertEqual(code, 200, "Expected 200 on %s" % pth)
            self.assertIn("2026-12-22", html)
            m = FORBIDDEN_WORDS.search(html)
            self.assertIsNone(m, "Forbidden word %r found on %s" % (m.group(0) if m else None, pth))

        code, sm = _req(self.base, "/sitemap.xml")
        self.assertEqual(code, 200)
        self.assertIn("/state-laws/</loc>", sm)
        self.assertIn("/alerts/</loc>", sm)

        for api_path in ("/v1/state-laws", "/v1/catalysts", "/v1/substances/16423-68-0"):
            code, raw = _req(self.base, api_path, headers=self.hdr)
            self.assertEqual(code, 200)
            m = FORBIDDEN_WORDS.search(raw)
            self.assertIsNone(m, "Forbidden word %r found in %s" % (m.group(0) if m else None, api_path))


if __name__ == "__main__":
    unittest.main()
