"""Run: python3 -m unittest discover -s tests -v   (stdlib only; starts its own server on 127.0.0.1:8799)"""
import json, os, subprocess, sys, threading, time, unittest, urllib.request, urllib.error
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["QUIET"] = "1"
from fdaapi import store, mcp, keys, server
from http.server import ThreadingHTTPServer

PORT = 8799
BASE = "http://127.0.0.1:%d" % PORT


def get(path, headers=None):
    req = urllib.request.Request(BASE + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def post(path, body, headers=None):
    h = {"Content-Type": "application/json"}; h.update(headers or {})
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers=h, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        keys.KEYS_DB = ROOT / "data" / "keys_test.db"
        if keys.KEYS_DB.exists():
            keys.KEYS_DB.unlink()
        cls.free = keys.create("free", "test"); cls.bulk = keys.create("bulk", "test")
        cls.srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); keys.KEYS_DB.unlink()

    def k(self):
        return {"Authorization": "Bearer " + self.free}

    # store
    def test_search_cas(self):
        r = store.search(cas="57-50-1")
        self.assertGreaterEqual(r["total"], 1)
        self.assertTrue(all(x["cas_number"] == "57-50-1" for x in r["results"]))

    def test_search_grn_forms(self):
        for g in ("1232", "GRN 001232", "grn1232"):
            r = store.search(grn=g)
            self.assertEqual(r["total"], 1); self.assertEqual(r["results"][0]["record_id"], "1232")

    def test_search_filters_and_dates(self):
        r = store.search(dataset="GRASNotices", date_from="2025-01-01", date_to="2025-12-31", sort="date_desc", limit=100)
        self.assertGreater(r["total"], 0)
        ds = [x["date_decision"] for x in r["results"]]
        self.assertTrue(all("2025-01-01" <= d <= "2025-12-31" for d in ds)); self.assertEqual(ds, sorted(ds, reverse=True))

    def test_bad_params(self):
        for kw in ({"dataset": "Nope"}, {"date_from": "12/1/2025"}, {"sort": "x"}, {"grn": "abc"}):
            with self.assertRaises(ValueError):
                store.search(**kw)

    def test_limit_capped(self):
        self.assertEqual(store.search(limit=1000)["limit"], 100)

    def test_record_and_raw(self):
        r = store.record("FoodSubstances", "SUCROSE")
        self.assertEqual(r["record"]["cas_number"], "57-50-1"); self.assertIn("original_fields", r)

    def test_datasets_18(self):
        d = store.datasets(); self.assertEqual(len(d), 18); self.assertEqual(sum(x["records"] for x in d), 16155)

    def test_gras_old_note(self):
        r = store.gras_notice("100"); self.assertTrue(any("Archive-It" in n for n in r["notes"]))

    # REST
    def test_api_meta_and_disclaimer(self):
        s, h, b = get("/v1/datasets", self.k()); j = json.loads(b)
        self.assertEqual(s, 200); self.assertIn("not affiliated", j["meta"]["disclaimer"].lower()); self.assertIn("X-RateLimit-Remaining", h)

    def test_api_404_400_401(self):
        self.assertEqual(get("/v1/records/GRASNotices/999999", self.k())[0], 404)
        self.assertEqual(get("/v1/substances?dataset=Nope", self.k())[0], 400)
        self.assertEqual(get("/v1/datasets", {"Authorization": "Bearer nope"})[0], 401)

    def test_api_gras(self):
        s, _, b = get("/v1/gras/1232", self.k()); j = json.loads(b)
        self.assertEqual(s, 200); self.assertEqual(j["grn"], "GRN 001232")

    def test_export_tier_gate(self):
        self.assertEqual(get("/v1/export/TOR.csv", self.k())[0], 403)
        s, _, b = get("/v1/export/TOR.csv", {"X-API-Key": self.bulk})
        self.assertEqual(s, 200); self.assertTrue(b.startswith(b"# Unofficial"))

    def test_quota(self):
        k = keys.create("free", "quota")
        ok = [keys.check(k, "x")[0] for _ in range(25)]
        self.assertTrue(all(ok))
        # exhaust monthly free quota (1,000) at a different minute to skip burst limit
        t = time.time()
        res = [keys.check(k, "x", now=t + 60 * (i + 1))[0] for i in range(980)]
        self.assertEqual(res.count(False), 5)

    def test_openapi_and_static(self):
        s, _, b = get("/openapi.json"); self.assertEqual(json.loads(b)["openapi"], "3.1.0")
        if (ROOT / "site" / "public" / "index.html").exists():
            s, _, b = get("/"); self.assertEqual(s, 200); self.assertIn(b"Not affiliated", b)
        self.assertEqual(get("/../../etc/passwd")[0], 404)

    def test_waitlist(self):
        self.assertEqual(post("/api/waitlist", {"email": "bad"})[0], 400)

    def test_legal_pages_if_built(self):
        # Terms/Privacy are only built when LEGAL_PAGES=1 or legal/PUBLISH exists; when present they must be complete and linked.
        if not (ROOT / "site" / "public" / "terms" / "index.html").exists():
            return
        for slug, needle in (("terms", b"Governing law"), ("privacy", b"Cookies and tracking")):
            s, _, b = get("/%s/" % slug); self.assertEqual(s, 200)
            self.assertIn(needle, b); self.assertIn(b"Last updated: December 14, 2026", b); self.assertIn(b"hello@labelclerk.com", b)
            self.assertEqual(b.count(b"<h1>"), 1)
        s, _, b = get("/"); self.assertIn(b'href="/terms/"', b); self.assertIn(b'href="/privacy/"', b); self.assertIn(b"agree to the", b)
        s, _, b = get("/sitemap.xml"); self.assertIn(b"/terms/</loc>", b); self.assertIn(b"/privacy/</loc>", b)

    # MCP
    def test_mcp_handshake_and_tools(self):
        s, h, b = post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        j = json.loads(b); self.assertEqual(j["result"]["protocolVersion"], "2025-06-18"); self.assertIn("Mcp-Session-Id", h)
        self.assertEqual(post("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        names = {t["name"] for t in json.loads(post("/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})[2])["result"]["tools"]}
        self.assertEqual(names, {"search_substances", "get_record", "get_gras_notice", "list_datasets", "recent_changes", "list_state_laws", "upcoming_catalysts", "search_ndi_notifications", "get_ndi_notification"})
        r = json.loads(post("/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_gras_notice", "arguments": {"grn": "1232"}}}, self.k())[2])
        self.assertFalse(r["result"]["isError"]); self.assertEqual(r["result"]["structuredContent"]["grn"], "GRN 001232")
        r = json.loads(post("/mcp", {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_record", "arguments": {"dataset": "TOR", "record_id": "nope"}}}, self.k())[2])
        self.assertTrue(r["result"]["isError"])

    def test_mcp_origin_rejected(self):
        self.assertEqual(post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Origin": "http://evil.example"})[0], 403)

    def test_mcp_stdio(self):
        p = subprocess.run([sys.executable, "-m", "fdaapi.mcp"], cwd=ROOT, capture_output=True, text=True, timeout=60,
                           input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}\n{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_datasets","arguments":{}}}\n')
        lines = [json.loads(l) for l in p.stdout.splitlines()]
        self.assertEqual(len(lines[1]["result"]["structuredContent"]["datasets"]), 18)



class TestStdioWithoutLocalDb(unittest.TestCase):
    def test_stdio_introspection_without_db(self):
        import shutil, tempfile
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(ROOT / "brand.json", Path(d) / "brand.json")
            for sub in ("fdaapi",):
                shutil.copytree(ROOT / sub, Path(d) / sub, ignore=shutil.ignore_patterns("__pycache__"))
            p = subprocess.run([sys.executable, "-m", "fdaapi.mcp"], cwd=d, capture_output=True, text=True, timeout=60,
                               input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n')
            self.assertEqual(p.returncode, 0, p.stderr)
            lines = [json.loads(l) for l in p.stdout.splitlines()]
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "label-clerk")
            self.assertEqual(len(lines[1]["result"]["tools"]), 9)

if __name__ == "__main__":
    unittest.main()
