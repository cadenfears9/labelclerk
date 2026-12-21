"""Unit tests for Phase 1: append-only change_events ledger, field/letter diffs, /v1/changes?detail=fields, MCP recent_changes, /changes/ page, and output-wording guardrails."""
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import sys
sys.path.insert(0, str(ROOT))

from fdaetl import ledger
from fdaapi import store, server, mcp, keys


def _make_db(path, datasets_rows=None, substances_rows=None, letters_rows=None, raw_tables=None):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE datasets (
          dataset TEXT PRIMARY KEY, table_name TEXT, title TEXT, source_url TEXT, listing_url TEXT, export_url TEXT,
          format TEXT, fda_last_updated TEXT, fda_records_found INTEGER, rows_loaded INTEGER, csv_rows INTEGER,
          fetched_at TEXT, notes TEXT, stats_json TEXT
        );
        CREATE TABLE substances (
          dataset TEXT NOT NULL, record_id TEXT NOT NULL,
          substance_name TEXT, cas_number TEXT, cas_source TEXT,
          notifier TEXT, other_names TEXT,
          date_received TEXT, date_decision TEXT, status TEXT, intended_use TEXT,
          source_url TEXT, letter_url TEXT, letter_source_type TEXT, notice_url TEXT,
          inventory_last_updated TEXT, fetched_at TEXT, row_hash TEXT,
          PRIMARY KEY (dataset, record_id)
        );
        CREATE TABLE change_log (run_at TEXT, dataset TEXT, record_id TEXT, change TEXT);
        CREATE TABLE build_info (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE letters (
          grn TEXT NOT NULL, source_url TEXT NOT NULL, doc_label TEXT, file TEXT, format TEXT,
          letter_date TEXT, letter_date_source TEXT, fda_response TEXT, listing_status TEXT,
          subject TEXT, intended_use TEXT, conditions TEXT, is_correction INTEGER,
          pages INTEGER, chars INTEGER, needs_ocr INTEGER, text TEXT, fetched_at TEXT, extracted_at TEXT,
          PRIMARY KEY (grn, source_url)
        );
    """)
    ledger.ensure_schema(con)
    con.execute("INSERT INTO build_info VALUES ('built_at', '2026-12-21T00:00:00Z')")
    for d in (datasets_rows or []):
        con.execute(
            "INSERT INTO datasets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d["dataset"], d.get("table_name", d["dataset"].lower()), d.get("title", d["dataset"]),
             d.get("source_url", "https://example.fda.gov/" + d["dataset"]), "", None, "csv",
             d.get("fda_last_updated", "12/20/2026"), d.get("rows_loaded", 1), d.get("rows_loaded", 1),
             d.get("rows_loaded", 1), "2026-12-21T00:00:00Z", None, "{}"),
        )
    for s in (substances_rows or []):
        con.execute(
            "INSERT INTO substances VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (s["dataset"], str(s["record_id"]), s.get("substance_name"), s.get("cas_number"),
             s.get("cas_source"), s.get("notifier"), s.get("other_names"), s.get("date_received"),
             s.get("date_decision"), s.get("status"), s.get("intended_use"),
             s.get("source_url", "https://www.hfpappexternal.fda.gov/scripts/fdcc/index.cfm?set=%s&id=%s" % (s["dataset"], s["record_id"])),
             s.get("letter_url"), s.get("letter_source_type"), s.get("notice_url"),
             s.get("inventory_last_updated", "12/20/2026"), s.get("fetched_at", "2026-12-21T00:00:00Z"),
             s.get("row_hash", "h1")),
        )
    for lt in (letters_rows or []):
        con.execute(
            "INSERT INTO letters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(lt["grn"]), lt["source_url"], lt.get("doc_label", "FDA Letter"), lt.get("file", "l.pdf"),
             lt.get("format", "pdf"), lt.get("letter_date", "2026-12-01"), "signature_block",
             lt.get("fda_response", "no questions"), lt.get("listing_status", "FDA has no questions"),
             lt.get("subject", "Test substance"), lt.get("intended_use", "For use in food"),
             lt.get("conditions", "[]"), lt.get("is_correction", 0), 2, 1000, 0, "text",
             "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
        )
    for tname, rows in (raw_tables or {}).items():
        con.execute('CREATE TABLE "%s" (record_id TEXT, extra_col TEXT, fetched_at TEXT, row_hash TEXT)' % tname)
        for r in rows:
            con.execute('INSERT INTO "%s" VALUES (?,?,?,?)' % tname, r)
    con.commit()
    return con


class TestLedgerDiff(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.p = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_identical_build_zero_events_and_noise_guard(self):
        ds = [{"dataset": "GRASNotices", "table_name": "gras_notices", "fda_last_updated": "12/20/2026"}]
        s1 = [{"dataset": "GRASNotices", "record_id": "1232", "substance_name": "Lactase  enzyme",
               "cas_number": "9031-11-2", "status": "FDA has no questions", "row_hash": "aaa",
               "fetched_at": "2026-12-13T00:00:00Z"}]
        s2 = [{"dataset": "GRASNotices", "record_id": "1232", "substance_name": "Lactase enzyme",
               "cas_number": "9031-11-2", "status": "FDA has no questions ", "row_hash": "bbb",
               "fetched_at": "2026-12-21T00:00:00Z"}]
        old = _make_db(self.p / "old.db", ds, s1, raw_tables={"gras_notices": [("1232", "note   one", "2026-12-13T00:00:00Z", "aaa")]})
        new = _make_db(self.p / "new.db", ds, s2, raw_tables={"gras_notices": [("1232", "note one", "2026-12-21T00:00:00Z", "bbb")]})
        n, legacy, warns = ledger.diff_substances(old, new, run_id="r1", detected_at="2026-12-21T12:00:00Z", log=lambda *a: None)
        self.assertEqual(n, 0)
        self.assertEqual(legacy, [])
        self.assertEqual(warns, [])
        old.close(); new.close()

    def test_gras_status_change_field_diff(self):
        ds = [{"dataset": "GRASNotices", "table_name": "gras_notices", "fda_last_updated": "12/21/2026"}]
        src = "https://www.hfpappexternal.fda.gov/scripts/fdcc/index.cfm?set=GRASNotices&id=1232"
        s1 = [{"dataset": "GRASNotices", "record_id": "1232", "substance_name": "Lactase",
               "cas_number": "9031-11-2", "status": "Pending", "source_url": src, "row_hash": "h1"}]
        s2 = [{"dataset": "GRASNotices", "record_id": "1232", "substance_name": "Lactase",
               "cas_number": "9031-11-2", "status": "FDA has no questions", "source_url": src, "row_hash": "h2"}]
        old = _make_db(self.p / "old.db", ds, s1)
        new = _make_db(self.p / "new.db", ds, s2)
        n, legacy, warns = ledger.diff_substances(old, new, run_id="r2", detected_at="2026-12-21T12:00:00Z", log=lambda *a: None)
        self.assertEqual(n, 1)
        self.assertEqual(len(legacy), 1)
        ev = dict(zip(
            ["event_id", "run_id", "entity_type", "entity_id", "dataset", "cas", "grn", "change", "field",
             "old_val", "new_val", "detected_at", "source_url", "as_of_date", "prev_hash", "new_hash"],
            new.execute("SELECT * FROM change_events").fetchone(),
        ))
        self.assertEqual(ev["entity_type"], "substance")
        self.assertEqual(ev["entity_id"], "GRASNotices:1232")
        self.assertEqual(ev["grn"], "1232")
        self.assertEqual(ev["cas"], "9031-11-2")
        self.assertEqual(ev["change"], "changed")
        self.assertEqual(ev["field"], "status")
        self.assertEqual(ev["old_val"], "Pending")
        self.assertEqual(ev["new_val"], "FDA has no questions")
        self.assertEqual(ev["source_url"], src)
        self.assertEqual(ev["as_of_date"], "12/21/2026")
        self.assertEqual(ev["prev_hash"], "h1")
        self.assertEqual(ev["new_hash"], "h2")
        old.close(); new.close()

    def test_added_and_removed_and_untracked_row_change(self):
        ds = [{"dataset": "TOR", "table_name": "tor", "fda_last_updated": "12/21/2026"}]
        s1 = [
            {"dataset": "TOR", "record_id": "1", "substance_name": "Old Polymer", "row_hash": "h1"},
            {"dataset": "TOR", "record_id": "2", "substance_name": "Stable Polymer", "row_hash": "h2"},
        ]
        s2 = [
            {"dataset": "TOR", "record_id": "2", "substance_name": "Stable Polymer", "row_hash": "h2_new"},
            {"dataset": "TOR", "record_id": "3", "substance_name": "New Polymer", "row_hash": "h3"},
        ]
        old = _make_db(self.p / "old.db", ds, s1, raw_tables={"tor": [("2", "cfr 177.1", "t1", "h2")]})
        new = _make_db(self.p / "new.db", ds, s2, raw_tables={"tor": [("2", "cfr 177.2", "t2", "h2_new")]})
        n, _, _ = ledger.diff_substances(old, new, run_id="r3", detected_at="2026-12-21T12:00:00Z", log=lambda *a: None)
        self.assertEqual(n, 3)
        rows = {(r[0], r[1], r[2]) for r in new.execute("SELECT entity_id, change, field FROM change_events")}
        self.assertEqual(rows, {("TOR:3", "added", None), ("TOR:1", "removed", None), ("TOR:2", "changed", "row")})
        old.close(); new.close()

    def test_letter_diff_added_changed_removed(self):
        ds = [{"dataset": "GRASNotices", "table_name": "gras_notices", "fda_last_updated": "12/21/2026"}]
        subs = [
            {"dataset": "GRASNotices", "record_id": "1232", "substance_name": "Lactase", "cas_number": "9031-11-2"},
            {"dataset": "GRASNotices", "record_id": "1233", "substance_name": "Stevia", "cas_number": "57817-89-7"},
        ]
        l1 = [
            {"grn": "1232", "source_url": "https://www.fda.gov/media/1/download", "fda_response": "insufficient basis", "conditions": '["max 1%"]'},
            {"grn": "1233", "source_url": "https://www.fda.gov/media/old/download", "fda_response": "no questions"},
        ]
        con = _make_db(self.p / "letters.db", ds, subs, l1)
        snap = ledger.snapshot_letters(con)
        # Rebuild letters with: 1232 response changed, 1233 old removed, 1233 new added
        con.execute("DELETE FROM letters")
        for lt in [
            {"grn": "1232", "source_url": "https://www.fda.gov/media/1/download", "fda_response": "no questions", "conditions": '["max  1%"]'},
            {"grn": "1233", "source_url": "https://www.fda.gov/media/new/download", "fda_response": "no questions"},
        ]:
            con.execute(
                "INSERT INTO letters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (lt["grn"], lt["source_url"], "FDA Letter", "l.pdf", "pdf", "2026-12-01", "signature_block",
                 lt["fda_response"], "FDA has no questions", "Sub", "For use in food", lt.get("conditions", "[]"), 0,
                 2, 1000, 0, "text", "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
            )
        n, warns = ledger.diff_letters(snap, con, run_id="rl1", detected_at="2026-12-21T13:00:00Z", log=lambda *a: None)
        self.assertEqual(warns, [])
        # conditions only had whitespace diff ("max 1%" vs "max  1%") -> ignored; only fda_response changed + 1 added + 1 removed = 3
        self.assertEqual(n, 3)
        evs = {(r[0], r[1], r[2], r[3], r[4]) for r in con.execute("SELECT entity_type, grn, change, field, new_val FROM change_events")}
        self.assertEqual(evs, {
            ("letter", "1232", "changed", "fda_response", "no questions"),
            ("letter", "1233", "added", None, "no questions"),
            ("letter", "1233", "removed", None, None),
        })
        con.close()

    def test_append_only_preservation_across_rebuilds(self):
        ds = [{"dataset": "GRASNotices", "table_name": "gras_notices", "fda_last_updated": "12/20/2026"}]
        s1 = [{"dataset": "GRASNotices", "record_id": "1001", "substance_name": "A", "status": "Pending", "row_hash": "h1"}]
        s2 = [{"dataset": "GRASNotices", "record_id": "1001", "substance_name": "A", "status": "No questions", "row_hash": "h2"}]
        s3 = [{"dataset": "GRASNotices", "record_id": "1001", "substance_name": "A", "status": "No questions", "row_hash": "h2"},
              {"dataset": "GRASNotices", "record_id": "1002", "substance_name": "B", "status": "Pending", "row_hash": "h3"}]
        db1 = _make_db(self.p / "db1.db", ds, s1)
        db2 = _make_db(self.p / "db2.db", ds, s2)
        ledger.copy_prior_ledger(db1, db2)
        ledger.diff_substances(db1, db2, run_id="run1", detected_at="2026-12-20T00:00:00Z", log=lambda *a: None)
        ev1 = db2.execute("SELECT event_id, run_id, field, old_val, new_val FROM change_events").fetchall()
        self.assertEqual(ev1, [(1, "run1", "status", "Pending", "No questions")])

        db3 = _make_db(self.p / "db3.db", ds, s3)
        ledger.copy_prior_ledger(db2, db3)
        ledger.diff_substances(db2, db3, run_id="run2", detected_at="2026-12-21T00:00:00Z", log=lambda *a: None)
        evs = db3.execute("SELECT event_id, run_id, entity_id, change FROM change_events ORDER BY event_id").fetchall()
        self.assertEqual(evs, [
            (1, "run1", "GRASNotices:1001", "changed"),
            (2, "run2", "GRASNotices:1002", "added"),
        ])
        runs = db3.execute("SELECT run_id FROM refresh_runs ORDER BY started_at").fetchall()
        self.assertEqual([r[0] for r in runs], ["run1", "run2"])
        db1.close(); db2.close(); db3.close()

    def test_20_percent_sanity_guard(self):
        ds = [{"dataset": "GRASNotices", "table_name": "gras_notices", "fda_last_updated": "12/21/2026"}]
        s1 = [{"dataset": "GRASNotices", "record_id": str(i), "substance_name": "Sub %d" % i, "row_hash": "h%d" % i} for i in range(1, 21)]
        # Remove 10 of 20 rows (50% > 20%)
        s2 = s1[:10]
        old = _make_db(self.p / "old.db", ds, s1)
        new = _make_db(self.p / "new.db", ds, s2)
        n, legacy, warns = ledger.diff_substances(old, new, run_id="rguard", detected_at="2026-12-21T12:00:00Z", log=lambda *a: None)
        self.assertEqual(n, 0)
        self.assertEqual(legacy, [])
        self.assertEqual(len(warns), 1)
        self.assertIn("SANITY GUARD", warns[0])
        self.assertEqual(new.execute("SELECT COUNT(*) FROM change_events").fetchone()[0], 0)
        run_note = new.execute("SELECT notes FROM refresh_runs WHERE run_id='rguard'").fetchone()[0]
        self.assertIn("SANITY GUARD", run_note)
        old.close(); new.close()

    def test_save_snapshot_and_pruning(self):
        dbp = self.p / "fda.db"
        dbp.write_bytes(b"sqlite-dummy")
        sdir = self.p / "snapshots"
        sdir.mkdir()
        stale = sdir / "fda-20200101T000000Z.db"
        stale.write_bytes(b"old")
        old_ts = time.time() - (400 * 86400)
        os.utime(stale, (old_ts, old_ts))
        dest = ledger.save_snapshot(db_path=dbp, run_id="20261221T120000Z", snapshots_dir=sdir, keep_days=365, log=lambda *a: None)
        self.assertTrue(dest.exists())
        self.assertFalse(stale.exists())


class TestChangesAPIAndMCP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory()
        p = Path(cls.td.name)
        cls.orig_db = store.DB_PATH
        cls.orig_keys_db = keys.KEYS_DB
        cls.db_path = p / "test_fda.db"
        ds = [
            {"dataset": "GRASNotices", "table_name": "gras_notices", "title": "GRAS Notices", "fda_last_updated": "12/21/2026"},
            {"dataset": "TOR", "table_name": "tor", "title": "Threshold of Regulation Exemptions", "fda_last_updated": "12/21/2026"},
        ]
        subs = [
            {"dataset": "GRASNotices", "record_id": "1232", "substance_name": "Lactase", "cas_number": "9031-11-2",
             "date_decision": "2026-12-01", "status": "FDA has no questions"},
        ]
        con = _make_db(cls.db_path, ds, subs)
        con.execute("INSERT INTO change_log VALUES ('2026-12-21T10:00:00Z', 'GRASNotices', '1232', 'changed')")
        con.execute(
            "INSERT INTO change_events VALUES (1, 'run1', 'substance', 'GRASNotices:1232', 'GRASNotices', "
            "'9031-11-2', '1232', 'changed', 'status', 'Pending', 'FDA has no questions', '2026-12-21T10:00:00Z', "
            "'https://www.hfpappexternal.fda.gov/scripts/fdcc/index.cfm?set=GRASNotices&id=1232', '12/21/2026', 'h1', 'h2')"
        )
        con.execute(
            "INSERT INTO change_events VALUES (2, 'run1', 'letter', '1232:https://www.fda.gov/media/1/download', 'GRASNotices', "
            "'9031-11-2', '1232', 'added', NULL, NULL, 'no questions', '2026-12-21T10:05:00Z', "
            "'https://www.fda.gov/media/1/download', '12/21/2026', NULL, NULL)"
        )
        con.commit()
        con.close()

        def _restore():
            store.DB_PATH = cls.orig_db
            store.reset_conn()
            keys.KEYS_DB = cls.orig_keys_db
        cls.addClassCleanup(_restore)
        store.DB_PATH = cls.db_path
        store.reset_conn()
        keys.KEYS_DB = p / "keys.db"
        cls.api_key = keys.create("pro", "test")
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        store.DB_PATH = cls.orig_db
        store.reset_conn()
        keys.KEYS_DB = cls.orig_keys_db
        cls.td.cleanup()

    def _get(self, path):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path),
                                     headers={"Authorization": "Bearer " + self.api_key})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_legacy_shape_unchanged(self):
        code, body = self._get("/v1/changes?since=2026-12-01")
        self.assertEqual(code, 200)
        self.assertIn("changes", body)
        self.assertIn("latest_gras_decisions", body)
        self.assertNotIn("detail", body)
        self.assertEqual(len(body["changes"]), 1)
        self.assertEqual(set(body["changes"][0].keys()), {"run_at", "dataset", "record_id", "change"})

    def test_detail_fields_and_filters(self):
        code, body = self._get("/v1/changes?detail=fields")
        self.assertEqual(code, 200)
        self.assertEqual(body["detail"], "fields")
        self.assertEqual(body["total"], 2)
        self.assertEqual(len(body["changes"]), 2)
        # Newest first: event_id 2 (letter) then event_id 1 (substance)
        self.assertEqual(body["changes"][0]["entity_type"], "letter")
        self.assertEqual(body["changes"][1]["field"], "status")
        self.assertEqual(body["changes"][1]["old_val"], "Pending")
        self.assertEqual(body["changes"][1]["new_val"], "FDA has no questions")
        self.assertIn("source_url", body["changes"][1])
        self.assertIn("as_of_date", body["changes"][1])

        code2, body2 = self._get("/v1/changes?detail=fields&entity_type=letter&grn=GRN%20001232")
        self.assertEqual(code2, 200)
        self.assertEqual(body2["total"], 1)
        self.assertEqual(body2["changes"][0]["entity_type"], "letter")

        code3, body3 = self._get("/v1/changes?detail=fields&cas=9031-11-2&change=changed&limit=1&offset=0")
        self.assertEqual(code3, 200)
        self.assertEqual(body3["total"], 1)
        self.assertEqual(body3["changes"][0]["field"], "status")

    def test_bad_params_return_400(self):
        for bad in (
            "/v1/changes?detail=bogus",
            "/v1/changes?entity_type=bogus",
            "/v1/changes?change=deleted",
            "/v1/changes?dataset=NoSuchDataset",
            "/v1/changes?grn=abc",
            "/v1/changes?offset=-1",
            "/v1/changes?limit=abc",
            "/v1/changes?unknown_param=1",
        ):
            code, _ = self._get(bad)
            self.assertEqual(code, 400, "Expected 400 for %s" % bad)

    def test_openapi_documents_new_changes_params(self):
        code, spec = self._get("/openapi.json")
        self.assertEqual(code, 200)
        pnames = {p["name"] for p in spec["paths"]["/v1/changes"]["get"]["parameters"]}
        for expected in ("since", "dataset", "detail", "cas", "grn", "entity_type", "change", "limit", "offset"):
            self.assertIn(expected, pnames)

    def test_mcp_recent_changes_tool(self):
        tool = next(t for t in mcp.tools() if t["name"] == "recent_changes")
        props = set(tool["inputSchema"]["properties"].keys())
        for expected in ("since", "dataset", "detail", "cas", "grn", "entity_type", "change", "limit", "offset"):
            self.assertIn(expected, props)

        res = mcp.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "recent_changes", "arguments": {"detail": "fields", "grn": "1232", "entity_type": "substance"}},
        })
        sc = res["result"]["structuredContent"]
        self.assertFalse(res["result"]["isError"])
        self.assertEqual(sc["total"], 1)
        self.assertEqual(sc["changes"][0]["field"], "status")
        self.assertEqual(sc["changes"][0]["new_val"], "FDA has no questions")

        bad = mcp.handle({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "recent_changes", "arguments": {"bogus": 1}},
        })
        self.assertTrue(bad["result"]["isError"])


class TestChangesPageAndGuardrails(unittest.TestCase):
    BANNED_OUTPUT_RE = re.compile(r"\b(compliant|verified|certified)\b", re.I)
    BANNED_AI_RE = re.compile(r"\b(claude|anthropic)\b", re.I)

    def test_changes_page_populated_and_empty(self):
        sys.path.insert(0, str(ROOT / "site"))
        import build_site
        build_site.BUILT = "2026-12-21T00:00:00Z"
        ds_map = {"GRASNotices": "GRAS Notices"}

        empty_html = build_site.changes_page([], ds_map)
        self.assertIn("No refresh diffs recorded yet", empty_html)
        self.assertIn("/v1/changes?detail=fields", empty_html)
        self.assertIsNone(self.BANNED_OUTPUT_RE.search(empty_html))
        self.assertIsNone(self.BANNED_AI_RE.search(empty_html))

        events = [
            {"event_id": 2, "run_id": "r1", "entity_type": "letter", "entity_id": "1232:https://www.fda.gov/media/1/download",
             "dataset": "GRASNotices", "cas": "9031-11-2", "grn": "1232", "change": "changed", "field": "fda_response",
             "old_val": "insufficient basis", "new_val": "no questions", "detected_at": "2026-12-21T10:05:00Z",
             "source_url": "https://www.fda.gov/media/1/download", "as_of_date": "12/21/2026"},
            {"event_id": 1, "run_id": "r1", "entity_type": "substance", "entity_id": "GRASNotices:1232",
             "dataset": "GRASNotices", "cas": "9031-11-2", "grn": "1232", "change": "changed", "field": "status",
             "old_val": "Pending", "new_val": "FDA has no questions", "detected_at": "2026-12-20T10:00:00Z",
             "source_url": "https://www.hfpappexternal.fda.gov/scripts/fdcc/index.cfm?set=GRASNotices&id=1232",
             "as_of_date": "12/20/2026"},
        ]
        pop_html = build_site.changes_page(events, ds_map)
        self.assertIn("Detected 2026-12-21", pop_html)
        self.assertIn("Detected 2026-12-20", pop_html)
        self.assertLess(pop_html.index("Detected 2026-12-21"), pop_html.index("Detected 2026-12-20"))
        self.assertIn("shows <code>status</code> changed from", pop_html)
        self.assertIn("https://www.fda.gov/media/1/download", pop_html)
        self.assertIsNone(self.BANNED_OUTPUT_RE.search(pop_html))
        self.assertIsNone(self.BANNED_AI_RE.search(pop_html))

    def test_built_site_changes_sitemap_and_guardrails(self):
        pub = ROOT / "site" / "public"
        if not (pub / "index.html").exists():
            self.skipTest("site/public not built")
        changes_file = pub / "changes" / "index.html"
        self.assertTrue(changes_file.exists(), "/changes/index.html missing")
        sm = (pub / "sitemap.xml").read_text(encoding="utf-8")
        self.assertIn("/changes/</loc>", sm)

        # Guardrail scan across core generated pages
        for rel in ("index.html", "changes/index.html", "datasets/index.html", "docs/index.html"):
            txt = (pub / rel).read_text(encoding="utf-8")
            m_out = self.BANNED_OUTPUT_RE.search(txt)
            self.assertIsNone(m_out, "Banned output word %r found in %s" % (m_out.group(0) if m_out else None, rel))
            m_ai = self.BANNED_AI_RE.search(txt)
            self.assertIsNone(m_ai, "Banned AI mention %r found in %s" % (m_ai.group(0) if m_ai else None, rel))

    def test_api_and_mcp_text_guardrails(self):
        # Scan OpenAPI JSON, MCP instructions/tool schemas, and store.recent_changes output
        blobs = {
            "openapi": json.dumps(server.openapi()),
            "mcp_instructions": mcp.INSTRUCTIONS,
            "mcp_tools": json.dumps(mcp.tools()),
            "disclaimer": store.DISCLAIMER,
            "recent_changes_summary": json.dumps(store.recent_changes()),
            "recent_changes_fields": json.dumps(store.recent_changes(detail="fields")),
        }
        for label, txt in blobs.items():
            m_out = self.BANNED_OUTPUT_RE.search(txt)
            self.assertIsNone(m_out, "Banned output word %r found in %s" % (m_out.group(0) if m_out else None, label))
            m_ai = self.BANNED_AI_RE.search(txt)
            self.assertIsNone(m_ai, "Banned AI mention %r found in %s" % (m_ai.group(0) if m_ai else None, label))


if __name__ == "__main__":
    unittest.main()
