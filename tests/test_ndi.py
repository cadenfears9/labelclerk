"""Tests for the FDA NDIN list (dietary supplements) Phase 1: data hygiene, REST /v1/ndi, optional include_ndi,
datasets/changes, MCP tools, Team CSV export, and the static /ndi/ page."""
import csv
import io
import json
import re
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import openpyxl

from fdaapi import keys, mcp, server, store
from fdaetl import ndi

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw" / "ndi"
PUBLIC = ROOT / "site" / "public"
FORBIDDEN = re.compile(r"\b(compliant|verified|certified|approved|claude|anthropic)\b", re.IGNORECASE)
BROKEN = re.compile(r"Sheet1!|Mar2021!|\[\d\]")


def _req(base, path, headers=None):
    r = urllib.request.Request(base + path, headers=dict(headers or {}))
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace"), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)


def _rpc(name, args=None):
    return mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}})


class TestNdiData(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = sqlite3.connect("file:%s?mode=ro" % (ROOT / "data" / "fda.db"), uri=True)
        cls.c.row_factory = sqlite3.Row

    def test_row_count_and_unique(self):
        n, u = self.c.execute("SELECT COUNT(*), COUNT(DISTINCT ndin) FROM ndi_notifications").fetchone()
        self.assertEqual(n, 1372)
        self.assertEqual(u, 1372)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM substances").fetchone()[0], 16155)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM datasets").fetchone()[0], 18)

    def test_broken_formula_rows_recovered(self):
        rows = {r["ndin"]: r for r in self.c.execute("SELECT * FROM ndi_notifications WHERE ndin BETWEEN 1213 AND 1226")}
        expected = {
            1213: ("Momordica charantia", "NutraLife Ltd., Co", "2021-08-03", "2021-09-22"),
            1214: ("Rhamnox 50", "REJIMUS, INC.", "2021-08-13", "2021-10-14"),
            1217: ("Banana stamen extract", "TCI Co., Ltd.", "2021-08-19", "2021-09-22"),
            1218: ("Serratiopeptidase", "Meteoric Biopharmaceuticals Pvt Ltd", "2021-08-23", "2021-09-13"),
            1221: ("Lactobacillus curvatus HY7601", "hy Co., Ltd.", "2021-08-30", "2021-11-05"),
            1222: ("Ginsenose", "Proteinworks Co. Inc.", "2021-09-03", "2021-11-10"),
            1226: ("OmeGo", "Hofseth BioCare ASA", "2021-09-10", "2021-11-17"),
        }
        for nd in range(1213, 1222):
            r = rows[nd]
            for col in ("report_no_regulations_gov", "ingredient_name", "firm", "date_submission_raw", "date_fda_response_raw"):
                self.assertTrue(r[col], "NDIN %s missing %s" % (nd, col))
            self.assertIn("repaired_from_pdf", json.loads(r["data_quality_flags"]))
        for nd, (name, firm, sub, resp) in expected.items():
            r = rows[nd]
            self.assertEqual((r["ingredient_name"], r["firm"], r["date_submission"], r["date_fda_response"]), (name, firm, sub, resp), nd)
        for tbl in ("ndi_notifications",):
            for r in self.c.execute("SELECT * FROM %s" % tbl):
                for v in tuple(r):
                    if isinstance(v, str):
                        self.assertIsNone(BROKEN.search(v), "broken formula text left: %r" % v)

    def test_links_verbatim(self):
        ws = openpyxl.load_workbook(RAW / "ndin.xlsx").active
        src = {}
        for row in ws.iter_rows(min_row=2):
            if row[0].value is None:
                continue
            src[int(row[0].value)] = row[0].hyperlink.target if row[0].hyperlink else None
        db = {r["ndin"]: (r["regulations_gov_url"], r["link_status"]) for r in self.c.execute("SELECT ndin, regulations_gov_url, link_status FROM ndi_notifications")}
        self.assertEqual(set(src), set(db))
        for nd, link in src.items():
            self.assertEqual(db[nd][0], link, "NDIN %s link changed" % nd)
            self.assertEqual(db[nd][1], "linked" if link else "no_link")
        self.assertEqual(sum(1 for v in db.values() if v[1] == "no_link"), 25)
        # NDIN 1-537: the link can carry the older report number, so it must be FDA's own link, not one built from the NDIN.
        self.assertTrue(db[1][0].startswith("https://www.regulations.gov/"))
        self.assertIn(3, db)
        self.assertIsNone(db[718][0])

    def test_malformed_dates_preserved(self):
        for nd, raw in ((1199, "5/3/20201"), (1368, "10/282024")):
            r = self.c.execute("SELECT * FROM ndi_notifications WHERE ndin=?", (nd,)).fetchone()
            self.assertEqual(r["date_submission_raw"], raw)
            self.assertIsNone(r["date_submission"])
            self.assertIn("malformed_submission_date", json.loads(r["data_quality_flags"]))
            self.assertIsNotNone(r["date_fda_response"])

    def test_meta(self):
        m = dict(self.c.execute("SELECT key, value FROM ndi_meta").fetchall())
        self.assertEqual(m["content_current_as_of"], "2026-07-10")
        self.assertEqual(m["content_current_as_of_display"], "07/10/2026")
        self.assertEqual(m["rows_loaded"], "1372")
        self.assertTrue(m["source_url"].startswith("https://www.fda.gov/"))
        self.assertTrue(m["fetched_at"])

    def test_landing_page_discovery(self):
        info = ndi.parse_landing((RAW / "fda_ndi_list.html").read_text(encoding="utf-8"))
        self.assertEqual(info["content_current_as_of"], "2026-07-10")
        self.assertIn("/media/", info["xlsx_url"])
        self.assertTrue(info["xlsx_url"].startswith("https://www.fda.gov/media/"))
        self.assertTrue(info["pdf_url"].startswith("https://www.fda.gov/media/"))
        moved = (RAW / "fda_ndi_list.html").read_text(encoding="utf-8").replace("/media/193535/", "/media/299999/")
        self.assertIn("/media/299999/", ndi.parse_landing(moved)["xlsx_url"])

    def test_stdlib_reader_matches_openpyxl(self):
        rows = ndi.read_xlsx(RAW / "ndin.xlsx")
        self.assertEqual(len(rows), 1372)
        ws = openpyxl.load_workbook(RAW / "ndin.xlsx").active
        import datetime
        for i, r in enumerate(rows):
            ex = [ws.cell(i + 2, c).value for c in range(1, 7)]
            mine = [r["ndin"], r["report_no"], r["name"], r["firm"], r["submission"], r["response"]]
            for a, b in zip(ex, mine):
                if isinstance(a, datetime.datetime):
                    a = a.date()
                if isinstance(a, str) and a.startswith("="):
                    continue
                if a in (None, "") and b in (None, ""):
                    continue
                self.assertEqual(a, b)


class TestNdiRefreshDiff(unittest.TestCase):
    def test_reload_and_diff_emit_change_events(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "fda.db"
            shutil.copy(ROOT / "data" / "fda.db", db)
            res = ndi.load_into_db(db, log=None)
            self.assertEqual(res["rows_loaded"], 1372)
            self.assertEqual(res["change_events"], 0)
            c = sqlite3.connect(db)
            c.execute("DELETE FROM ndi_notifications WHERE ndin = 1460")
            c.execute("UPDATE ndi_notifications SET firm = 'Old Firm' WHERE ndin = 1459")
            c.commit(); c.close()
            res = ndi.load_into_db(db, log=None)
            self.assertEqual(res["change_events"], 2)
            c = sqlite3.connect(db)
            ev = c.execute("SELECT entity_type, entity_id, dataset, change, field, old_val FROM change_events WHERE dataset='NDINotifications' ORDER BY event_id").fetchall()
            c.close()
            self.assertEqual(len(ev), 2)
            kinds = {(e[1], e[3]) for e in ev}
            self.assertIn(("NDINotifications:1460", "added"), kinds)
            self.assertIn(("NDINotifications:1459", "changed"), kinds)
            self.assertTrue(all(e[0] == "ndi_notification" for e in ev))
            # carry-forward keeps the table across a simulated rebuild
            fresh = Path(d) / "fresh.db"
            sqlite3.connect(fresh).close()
            self.assertEqual(ndi.carry_forward(db, fresh), 1372)


class TestNdiApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls._orig_keys_db = keys.KEYS_DB
        keys.KEYS_DB = Path(cls.tmp.name) / "keys.db"
        keys._minute.clear()
        cls.hdr = {"Authorization": "Bearer " + keys.create("pro", label="ndi-test", email="ndi-test@example.com")}
        cls.team = {"Authorization": "Bearer " + keys.create("bulk", label="ndi-team", email="ndi-team@example.com")}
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

    def get(self, path, headers=None):
        code, raw, h = _req(self.base, path, headers or self.hdr)
        return code, raw

    def test_list_and_filters(self):
        code, raw = self.get("/v1/ndi")
        self.assertEqual(code, 200)
        d = json.loads(raw)
        self.assertEqual(d["total"], 1372)
        self.assertEqual(d["content_current_as_of"], "2026-07-10")
        self.assertEqual(d["content_current_as_of_display"], "07/10/2026")
        self.assertEqual(d["scope"], "dietary supplements")
        text = " ".join(d["caveats"])
        for phrase in ("does not constitute a finding by FDA", "90 days", "October 15, 1994", "dietary supplements only", "does not mean no notification was filed"):
            self.assertIn(phrase, text)
        self.assertIsNone(FORBIDDEN.search(raw))

        d = json.loads(self.get("/v1/ndi?q=NDIN%201444")[1])
        self.assertEqual([r["ndin"] for r in d["results"]], [1444])
        d = json.loads(self.get("/v1/ndi?firm=Sunrider")[1])
        self.assertGreaterEqual(d["total"], 1)
        self.assertTrue(all("sunrider" in r["firm"].lower() for r in d["results"]))
        d = json.loads(self.get("/v1/ndi?ingredient=stevia")[1])
        self.assertGreaterEqual(d["total"], 1)
        d = json.loads(self.get("/v1/ndi?response_from=2026-01-01&sort=response_desc&limit=5")[1])
        self.assertLessEqual(len(d["results"]), 5)
        self.assertTrue(all(r["date_fda_response"] >= "2026-01-01" for r in d["results"]))
        d1 = json.loads(self.get("/v1/ndi?limit=10&offset=10")[1])
        self.assertEqual(d1["results"][0]["ndin"], json.loads(self.get("/v1/ndi?limit=20")[1])["results"][10]["ndin"])
        self.assertEqual(self.get("/v1/ndi?response_from=yesterday")[0], 400)
        self.assertEqual(self.get("/v1/ndi?bogus=1")[0], 400)
        self.assertEqual(self.get("/v1/ndi?sort=weird")[0], 400)

    def test_single_record_and_404(self):
        code, raw = self.get("/v1/ndi/3")
        self.assertEqual(code, 200)
        r = json.loads(raw)["result"]
        self.assertEqual(r["ndin"], 3)
        self.assertEqual(r["regulations_gov_url"], "https://www.regulations.gov/document/FDA-1996-S-0502-0005")
        self.assertEqual(r["name_matches"]["match_type"], "exact_name_match")
        code, raw = self.get("/v1/ndi/718")
        self.assertEqual(code, 200)
        r = json.loads(raw)["result"]
        self.assertIsNone(r["regulations_gov_url"])
        self.assertEqual(r["link_status"], "no_link")
        code, raw = self.get("/v1/ndi/1199")
        r = json.loads(raw)["result"]
        self.assertEqual(r["date_submission_raw"], "5/3/20201")
        self.assertTrue(r["data_quality_notes"])
        for missing in ("21", "9999", "abc"):
            code, raw = self.get("/v1/ndi/" + missing)
            self.assertIn(code, (400, 404), missing)
        self.assertEqual(self.get("/v1/ndi/21")[0], 404)
        self.assertIn("07/10/2026", self.get("/v1/ndi/21")[1])

    def test_substances_default_excludes_ndi(self):
        d = json.loads(self.get("/v1/substances?q=stevia")[1])
        self.assertNotIn("ndi_notifications", d)
        self.assertTrue(all(r["dataset"] != "NDINotifications" for r in d["results"]))
        d2 = json.loads(self.get("/v1/substances?q=stevia&include_ndi=1")[1])
        self.assertEqual(d2["results"], d["results"])
        self.assertEqual(d2["total"], d["total"])
        self.assertIn("ndi_notifications", d2)
        self.assertGreaterEqual(d2["ndi_notifications"]["total"], 1)
        self.assertEqual(d2["ndi_notifications"]["scope"], "dietary supplements")

    def test_datasets_and_changes(self):
        d = json.loads(self.get("/v1/datasets")[1])
        self.assertEqual(len(d["datasets"]), 18)
        self.assertNotIn("NDINotifications", [x["dataset"] for x in d["datasets"]])
        rel = d["related_datasets"][0]
        self.assertEqual(rel["dataset"], "NDINotifications")
        self.assertEqual(rel["records"], 1372)
        self.assertEqual(rel["content_current_as_of"], "2026-07-10")
        self.assertEqual(self.get("/v1/changes?dataset=NDINotifications")[0], 200)
        self.assertEqual(self.get("/v1/changes?detail=fields&entity_type=ndi_notification")[0], 200)
        self.assertEqual(self.get("/v1/changes?dataset=Nope")[0], 400)
        self.assertEqual(self.get("/v1/substances?dataset=NDINotifications")[0], 400)
        self.assertEqual(self.get("/v1/changes")[0], 200)

    def test_team_csv_export(self):
        self.assertEqual(self.get("/v1/export/NDINotifications.csv")[0], 403)
        code, raw, h = _req(self.base, "/v1/export/NDINotifications.csv", self.team)
        self.assertEqual(code, 200)
        self.assertIn("text/csv", h.get("Content-Type", ""))
        lines = raw.splitlines()
        self.assertTrue(lines[0].startswith("# "))
        rows = list(csv.DictReader(io.StringIO("\n".join(lines[1:]))))
        self.assertEqual(len(rows), 1372)
        self.assertIsNone(BROKEN.search(raw))

    def test_openapi_lists_ndi(self):
        spec = json.loads(self.get("/openapi.json")[1])
        self.assertIn("/v1/ndi", spec["paths"])
        self.assertIn("/v1/ndi/{ndin}", spec["paths"])


class TestNdiMcp(unittest.TestCase):
    def test_tools_list(self):
        names = {t["name"] for t in mcp.tools()}
        self.assertIn("search_ndi_notifications", names)
        self.assertIn("get_ndi_notification", names)
        for t in mcp.tools():
            if "ndi" in t["name"]:
                self.assertIn("Dietary supplements only", t["description"])
                self.assertIsNone(FORBIDDEN.search(t["description"]))

    def test_search_and_get(self):
        r = _rpc("search_ndi_notifications", {"query": "stevia", "limit": 5})["result"]
        self.assertFalse(r["isError"])
        d = r["structuredContent"]
        self.assertGreaterEqual(d["total"], 1)
        self.assertEqual(d["content_current_as_of_display"], "07/10/2026")
        self.assertTrue(d["caveats"])
        d = _rpc("search_ndi_notifications", {"q": "1444"})["result"]["structuredContent"]
        self.assertEqual(d["results"][0]["ndin"], 1444)
        d = _rpc("get_ndi_notification", {"ndin": "NDIN 1"})["result"]["structuredContent"]
        self.assertEqual(d["result"]["ndin"], 1)
        self.assertTrue(d["result"]["regulations_gov_url"])
        self.assertTrue(_rpc("get_ndi_notification", {"ndin": 21})["result"]["isError"])
        self.assertTrue(_rpc("search_ndi_notifications", {"colour": "red"})["result"]["isError"])

    def test_search_substances_include_ndi(self):
        d = _rpc("search_substances", {"query": "stevia"})["result"]["structuredContent"]
        self.assertNotIn("ndi_notifications", d)
        d2 = _rpc("search_substances", {"query": "stevia", "include_ndi": True})["result"]["structuredContent"]
        self.assertIn("ndi_notifications", d2)
        self.assertEqual(d2["results"], d["results"])

    def test_list_datasets_and_recent_changes(self):
        d = _rpc("list_datasets")["result"]["structuredContent"]
        self.assertEqual(len(d["datasets"]), 18)
        self.assertEqual(d["related_datasets"][0]["dataset"], "NDINotifications")
        r = _rpc("recent_changes", {"dataset": "NDINotifications"})["result"]
        self.assertFalse(r["isError"])
        r = _rpc("recent_changes", {"detail": "fields", "entity_type": "ndi_notification"})["result"]
        self.assertFalse(r["isError"])


class TestNdiSite(unittest.TestCase):
    def test_index_page_and_sitemap(self):
        p = PUBLIC / "ndi" / "index.html"
        self.assertTrue(p.is_file(), "run python3 site/build_site.py first")
        s = p.read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r">NDIN \d+</a>", s)), 1372)
        self.assertIn("Content current as of 07/10/2026", s)
        for phrase in ("does not constitute a finding by FDA", "90 days", "October 15, 1994", "dietary supplements only"):
            self.assertIn(phrase, s)
        self.assertIn("5/3/20201", s)
        self.assertIn("10/282024", s)
        self.assertIsNone(BROKEN.search(s))
        self.assertIsNone(FORBIDDEN.search(s))
        self.assertFalse((PUBLIC / "ndi" / "1").exists(), "no per-NDIN detail pages in v1")
        sm = (PUBLIC / "sitemap.xml").read_text(encoding="utf-8")
        self.assertIn("/ndi/</loc>", sm)
        self.assertIn('href="/ndi/"', (PUBLIC / "index.html").read_text(encoding="utf-8"))
        self.assertIn('href="/ndi/"', (PUBLIC / "datasets" / "index.html").read_text(encoding="utf-8"))
        docs = (PUBLIC / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertIn("/v1/ndi", docs)


if __name__ == "__main__":
    unittest.main()
