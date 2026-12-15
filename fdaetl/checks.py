"""Data-quality checks -> reports/data_quality_report.md + .json (run after build)."""
import json
import random
import unicodedata
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone

from . import config as C
from .common import cas_checksum_ok, CAS_RE, iso_date, normalize_url
from .fetch import _get
from .htmlparse import parse_detail, squash, listing_meta
from .load import norm

KEY_FIELDS = ["substance_name", "cas_number", "notifier", "date_received", "date_decision", "status", "intended_use", "letter_url"]


def _k(u):
    return re.sub(r"^https?://", "", normalize_url(u))


def pct(n, d):
    return "%.1f%%" % (100.0 * n / d) if d else "n/a"


def run(seed=None, log=print, spot=True):
    db = sqlite3.connect(C.DB_PATH)
    db.row_factory = sqlite3.Row
    rep = {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    md = ["# Data quality report", "", "Generated %s (UTC) from %s" % (rep["generated_at"], C.DB_PATH), ""]

    # 1. row counts vs FDA's own page counts
    rows = []
    for d in db.execute("SELECT * FROM datasets ORDER BY dataset"):
        t = d["table_name"]
        n_tbl = db.execute('SELECT COUNT(*) FROM "%s"' % t).fetchone()[0]
        n_uni = db.execute("SELECT COUNT(*) FROM substances WHERE dataset=?", (d["dataset"],)).fetchone()[0]
        ok = n_tbl == d["fda_records_found"] == n_uni and (d["csv_rows"] in (None, n_tbl))
        rows.append(dict(dataset=d["dataset"], table=t, format=d["format"], fda_records_found=d["fda_records_found"], csv_rows=d["csv_rows"],
                         table_rows=n_tbl, unified_rows=n_uni, match=ok, fda_last_updated=d["fda_last_updated"]))
    rep["row_counts"] = rows
    md += ["## 1. Row counts vs FDA's pages", "", "'FDA says' = 'Records Found' on the live showAll listing page fetched in the same run.", "",
           "| dataset | format | FDA says | CSV rows | table rows | substances rows | match | FDA last updated |", "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (r["dataset"], r["format"], r["fda_records_found"], r["csv_rows"] if r["csv_rows"] is not None else "-",
                                                         r["table_rows"], r["unified_rows"], "yes" if r["match"] else "**NO**", r["fda_last_updated"]))
    md.append("")
    md.append("Total unified rows: %d" % sum(r["unified_rows"] for r in rows))
    md.append("")

    # 2. null rates for key fields
    md += ["## 2. Null rates for key fields (substances table)", "", "Percent of rows where the field is empty. '-' = field does not exist for that inventory by design.", "",
           "| dataset | rows | " + " | ".join(KEY_FIELDS) + " |", "|---|---|" + "---|" * len(KEY_FIELDS)]
    nulls = {}
    for r in rows:
        ds = r["dataset"]
        n = r["unified_rows"]
        cells = []
        nulls[ds] = {}
        for f in KEY_FIELDS:
            k = db.execute("SELECT COUNT(*) FROM substances WHERE dataset=? AND (%s IS NULL OR %s='')" % (f, f), (ds,)).fetchone()[0]
            nulls[ds][f] = k
            cells.append("-" if k == n and n > 0 and f in ("cas_number", "letter_url", "notifier", "date_received") and _by_design(ds, f) else pct(k, n))
        md.append("| %s | %d | %s |" % (ds, n, " | ".join(cells)))
    rep["null_counts"] = nulls
    md.append("")

    # 3. duplicates
    md += ["## 3. Duplicate IDs", ""]
    dup = db.execute("SELECT dataset, record_id, COUNT(*) c FROM (SELECT dataset, record_id FROM substances) GROUP BY 1,2 HAVING c>1").fetchall()
    md.append("- Duplicate (dataset, record_id) in substances: %d (primary key enforces uniqueness)" % len(dup))
    nullid = db.execute("SELECT dataset, COUNT(*) FROM substances WHERE record_id IS NULL OR record_id=''" ).fetchall()
    md.append("- Rows with no record_id: %d" % sum(r[1] for r in nullid))
    dn = db.execute("""SELECT dataset, COUNT(*) FROM (SELECT dataset, lower(substance_name) n FROM substances WHERE substance_name IS NOT NULL
                        GROUP BY dataset, n HAVING COUNT(*)>1) GROUP BY dataset""").fetchall()
    md.append("- Datasets with repeated substance names (not necessarily errors): " + (", ".join("%s: %d names" % (a, b) for a, b in dn) or "none"))
    dc = db.execute("""SELECT dataset, COUNT(*) FROM (SELECT dataset, cas_number FROM substances WHERE cas_number IS NOT NULL
                        GROUP BY dataset, cas_number HAVING COUNT(*)>1) GROUP BY dataset""").fetchall()
    md.append("- Datasets with a CAS number on more than one row: " + (", ".join("%s: %d CAS" % (a, b) for a, b in dc) or "none"))
    rep["duplicates"] = {"record_id": len(dup), "names": dict((a, b) for a, b in dn), "cas": dict((a, b) for a, b in dc)}
    md.append("")

    # 4. format / content checks
    md += ["## 4. Content checks", ""]
    probs = {}
    bad_cas = [r for r in db.execute("SELECT dataset, record_id, cas_number FROM substances WHERE cas_number IS NOT NULL")
               if not CAS_RE.fullmatch(r["cas_number"])]
    chk_fail = [r for r in db.execute("SELECT dataset, record_id, cas_number FROM substances WHERE cas_number IS NOT NULL AND cas_number NOT LIKE '977%'")
                if CAS_RE.fullmatch(r["cas_number"]) and not cas_checksum_ok(r["cas_number"])]
    probs["cas_bad_format"] = len(bad_cas)
    probs["cas_checksum_fail"] = len(chk_fail)
    md.append("- CAS numbers failing the pattern: %d; failing the check-digit test (excluding FDA's own 977xxx-xx-x IDs): %d%s" % (
        len(bad_cas), len(chk_fail), (" e.g. " + ", ".join("%s/%s=%s" % (r[0], r[1], r[2]) for r in chk_fail[:5])) if chk_fail else ""))
    for d in db.execute("SELECT dataset, table_name FROM datasets"):
        if d["dataset"] in ("FoodSubstances", "IndirectAdditives", "CEDI", "ColorAdditives", "Postmarket", "SCOGS"):
            cascol = [c[1] for c in db.execute('PRAGMA table_info("%s")' % d["table_name"]) if c[1].startswith("cas_")][0]
            raw_bad = db.execute('SELECT COUNT(*) FROM "%s" WHERE "%s" IS NOT NULL AND "%s" NOT GLOB \'[0-9]*-[0-9][0-9]-[0-9]\'' % (d["table_name"], cascol, cascol)).fetchone()[0]
            probs["cas_column_nonstandard_" + d["dataset"]] = raw_bad
            if raw_bad:
                ex = [r[0] for r in db.execute('SELECT "%s" FROM "%s" WHERE "%s" IS NOT NULL AND "%s" NOT GLOB \'[0-9]*-[0-9][0-9]-[0-9]\' LIMIT 3' % (cascol, d["table_name"], cascol, cascol))]
                md.append("- %s: %d rows whose CAS/ID column is not in NN-NN-N form (e.g. %s)" % (d["dataset"], raw_bad, ex))
    # unparsed dates
    unparsed = 0
    for d in db.execute("SELECT dataset, table_name FROM datasets"):
        for c in db.execute('PRAGMA table_info("%s")' % d["table_name"]):
            name = c[1]
            if name.startswith("date") and "note" not in name:
                for (v,) in db.execute('SELECT "%s" FROM "%s" WHERE "%s" IS NOT NULL' % (name, d["table_name"], name)):
                    if iso_date(v) is None:
                        unparsed += 1
                        probs.setdefault("unparsed_dates", []).append("%s.%s=%r" % (d["table_name"], name, v)) if unparsed <= 15 else None
    md.append("- Date-like columns whose values do not parse as a date: %d%s" % (unparsed, (" e.g. " + "; ".join(probs.get("unparsed_dates", [])[:6])) if unparsed else ""))
    # leftover markup / replacement chars
    leftover = 0
    pat = re.compile(r"<[a-zA-Z/][^>]*>|&#?[a-zA-Z0-9]+;|=T\(|\ufffd")
    for d in db.execute("SELECT table_name FROM datasets"):
        cols = [c[1] for c in db.execute('PRAGMA table_info("%s")' % d["table_name"]) if c[2] == "TEXT" and c[1] not in ("source_url", "fetched_at", "row_hash")]
        for row in db.execute('SELECT * FROM "%s"' % d["table_name"]):
            if any(isinstance(row[c], str) and pat.search(row[c]) for c in cols):
                leftover += 1
    probs["rows_with_leftover_markup"] = leftover
    md.append("- Rows still containing '<tag>', '&entity;', '=T(' or U+FFFD after cleaning: %d" % leftover)
    undec = sum(json.loads(r[0]).get("undecodable_bytes", 0) for r in db.execute("SELECT stats_json FROM datasets") if r[0])
    ragged = sum(json.loads(r[0]).get("ragged_rows", 0) for r in db.execute("SELECT stats_json FROM datasets") if r[0])
    md.append("- CSV bytes that could not be decoded as Windows-1252: %d; rows with the wrong number of fields: %d" % (undec, ragged))
    probs["undecodable_bytes"], probs["ragged_rows"] = undec, ragged

    # GRAS specifics
    g = lambda sql, *a: db.execute(sql, a).fetchall()
    gras = {}
    nums = sorted(int(r[0]) for r in g("SELECT record_id FROM substances WHERE dataset='GRASNotices'"))
    gaps = sorted(set(range(1, nums[-1] + 1)) - set(nums))
    gras["max_grn"], gras["gaps_in_numbering"] = nums[-1], gaps[:20]
    basis = Counter(r[0] for r in g('SELECT basis FROM gras_notices'))
    gras["basis_values"] = dict(basis)
    gras["closed_without_closure_date"] = g("SELECT COUNT(*) FROM substances WHERE dataset='GRASNotices' AND date_decision IS NULL AND status IS NOT NULL AND status != 'Pending'")[0][0]
    gras["pending"] = g("SELECT COUNT(*) FROM substances WHERE dataset='GRASNotices' AND status='Pending'")[0][0]
    gras["filing_date_missing"] = g("SELECT COUNT(*) FROM substances WHERE dataset='GRASNotices' AND date_received IS NULL")[0][0]
    gras["distinct_status_values"] = dict(Counter(r[0] for r in g("SELECT status FROM substances WHERE dataset='GRASNotices'")))
    mism = 0
    for r in g("SELECT s.record_id FROM substances s WHERE s.dataset='GRASNotices' AND s.status != 'Pending' AND s.letter_url IS NULL"):
        mism += 1
    gras["non_pending_without_letter_url"] = mism
    # detail vs listing letter agreement
    ld = {}
    for r in g("SELECT record_id, found_in, url FROM documents WHERE dataset='GRASNotices' AND doc_type='fda_letter'"):
        ld.setdefault(r[0], {}).setdefault(r[1], set()).add(r[2])
    dis = [k for k, v in ld.items() if "listing" in v and "detail" in v and v["listing"] != v["detail"]]
    only_detail = [k for k, v in ld.items() if "listing" not in v]
    gras["letter_listing_vs_detail_disagree"] = dis[:10]
    gras["letter_only_on_detail_page"] = only_detail[:10]
    md.append("- GRAS: highest GRN %d; GRN numbers with no record: %d%s; pending notices: %d; filing date missing in FDA CSV: %d of %d" % (
        gras["max_grn"], len(gaps), (" (%s)" % gaps[:10]) if gaps else "", gras["pending"], gras["filing_date_missing"], len(nums)))
    md.append("- GRAS 'Basis' values: %s" % dict(basis))
    md.append("- GRAS closed (non-pending) rows with no closure date: %d; non-pending rows with no letter URL: %d" % (gras["closed_without_closure_date"], mism))
    md.append("- GRAS letter URL on listing vs detail page disagree: %d; letter present only on detail page: %d" % (len(dis), len(only_detail)))
    rep["gras"] = gras
    rep["problems"] = probs
    md.append("")

    # 5. letter coverage
    md += ["## 5. Letter-link coverage", ""]
    cov = Counter()
    for r in g("SELECT letter_source_type FROM substances WHERE dataset='GRASNotices'"):
        cov[r[0] or "none"] += 1
    total = sum(cov.values())
    md.append("GRAS notices (letter_url in substances), %d records:" % total)
    md.append("")
    md += ["| source type | records | share |", "|---|---|---|"]
    for k in ("fda_pdf", "fda_html", "archive_it", "none"):
        md.append("| %s | %d | %s |" % (k, cov.get(k, 0), pct(cov.get(k, 0), total)))
    for k in cov:
        if k not in ("fda_pdf", "fda_html", "archive_it", "none"):
            md.append("| %s | %d | %s |" % (k, cov[k], pct(cov[k], total)))
    rep["gras_letter_coverage"] = dict(cov)
    pend = gras["pending"]
    md.append("")
    md.append("'none' = %d pending notices (no letter yet) + %d other." % (pend, cov.get("none", 0) - pend))
    rng = {}
    for lo, hi in ((1, 582), (583, 665), (666, 1354), (1355, 99999)):
        c = Counter((r[0] or "none") for r in g("SELECT letter_source_type FROM substances WHERE dataset='GRASNotices' AND CAST(record_id AS INTEGER) BETWEEN ? AND ?", lo, hi))
        rng["%d-%d" % (lo, min(hi, nums[-1]))] = dict(c)
    md.append("")
    md.append("By GRN range: " + "; ".join("%s: %s" % (k, v) for k, v in rng.items()))
    rep["gras_letter_by_range"] = rng
    nt = Counter((r[0]) for r in g("SELECT source_type FROM documents WHERE dataset='GRASNotices' AND doc_type='notice'"))
    md.append("")
    md.append("GRAS notice (the submission itself, from detail pages): %s links by type" % dict(nt))
    ac = g("SELECT COUNT(DISTINCT record_id) FROM documents WHERE dataset='GRASNotices' AND doc_type='additional_correspondence'")[0][0]
    md.append("GRNs with additional-correspondence links (supplemental or correction letters): %d" % ac)
    npc = Counter((r[0] or "none") for r in g("SELECT letter_source_type FROM substances WHERE dataset='NewProteinConsultations'"))
    md.append("New Protein Consultations letter_url by type: %s" % dict(npc))
    md.append("FCN: the FCN pages carry no letter or notice links (only environmental-decision documents, held under dataset ENV-FCN in the documents table: %s)." % dict(
        Counter(r[0] for r in g("SELECT source_type FROM documents WHERE dataset='ENV-FCN'"))))
    rep["fcn_letters"] = "none published on HFP pages"
    md.append("")

    # 6. spot checks against live pages
    md += ["## 6. Spot checks against live pages", ""]
    rnd = random.Random(seed if seed is not None else datetime.now().strftime("%Y%m%d%H%M%S"))
    cand = g("SELECT dataset, record_id, substance_name, cas_number, notifier, source_url FROM substances WHERE source_url LIKE '%&id=%'")
    picks = rnd.sample(cand, 10) if spot else []
    checks = []
    for r in picks:
        st, hdr, body = _get(r["source_url"])
        page = body.decode("utf-8", errors="replace")
        det = parse_detail(page)
        text = norm(squash(re.sub(r"<[^>]+>", " ", page)))
        name_seg = (r["substance_name"] or "").split(" | ")[0]
        res = {"dataset": r["dataset"], "record_id": r["record_id"], "url": r["source_url"], "http": st}
        res["name_on_page"] = norm(name_seg)[:60] in text if name_seg else None
        res["cas_on_page"] = (norm(r["cas_number"]) in text) if r["cas_number"] else None
        res["notifier_on_page"] = (norm(r["notifier"].split(" | ")[0])[:40] in text) if r["notifier"] else None
        res["ok"] = st == 200 and all(v is not False for v in (res["name_on_page"], res["cas_on_page"], res["notifier_on_page"]))
        checks.append(res)
    # batch B: 10 random GRAS notices - the stored letter/notice URLs must appear on the live detail page
    gcand = g("SELECT record_id, substance_name, notifier, date_decision, letter_url, notice_url, source_url FROM substances WHERE dataset='GRASNotices' AND source_url LIKE '%&id=%'")
    for r in (rnd.sample(gcand, 10) if spot else []):
        st, hdr, body = _get(r["source_url"])
        page = body.decode("utf-8", errors="replace")
        det = parse_detail(page)
        hrefs = {_k(l["href"]) for f in det["fields"].values() for l in f["links"]}
        text = norm(squash(re.sub(r"<[^>]+>", " ", page)))
        res = {"dataset": "GRASNotices", "record_id": r["record_id"], "url": r["source_url"], "http": st, "batch": "B"}
        res["name_on_page"] = norm(r["substance_name"].split(" | ")[0])[:60] in text
        res["cas_on_page"] = None
        res["notifier_on_page"] = (norm(r["notifier"].split(" | ")[0])[:40] in text) if r["notifier"] else None
        lok = (_k(r["letter_url"]) in hrefs) if r["letter_url"] else None
        res["letter_on_page"] = lok
        res["ok"] = st == 200 and all(v is not False for v in (res["name_on_page"], res["notifier_on_page"], res["letter_on_page"]))
        checks.append(res)
    rep["spot_checks"] = checks
    md += ["Batch A = 10 random records from any inventory; batch B = 10 random GRAS notices, also checking that the stored letter URL is a link on the live page.", "",
           "| batch | dataset | record | HTTP | name on page | CAS on page | notifier on page | letter URL on page | result |", "|---|---|---|---|---|---|---|---|---|"]
    for c in checks:
        f = lambda v: "-" if v is None else ("yes" if v else "NO")
        md.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (c.get("batch", "A"), c["dataset"], c["record_id"], c["http"], f(c["name_on_page"]), f(c["cas_on_page"]), f(c["notifier_on_page"]), f(c.get("letter_on_page")), "PASS" if c["ok"] else "FAIL"))
    md.append("")
    md.append("Passed %d of %d." % (sum(1 for c in checks if c["ok"]), len(checks)))
    md.append("")
    # CSV vs detail page agreement for GRAS (two independent FDA sources for the same facts)
    md += ["## 7. GRAS: CSV export vs the notice's own detail page", ""]
    from .htmlparse import parse_detail as _pd
    agree = Counter(); ex = {}
    for p in sorted((C.RAW / "detail" / "GRASNotices").glob("*.html")):
        det = _pd(p.read_text(encoding="utf-8", errors="replace"))
        row = db.execute("SELECT g.substance, g.notifier, g.intended_use, g.date_of_closure FROM gras_notices g WHERE g.record_id=?", (p.stem,)).fetchone()
        if not row:
            agree["no_csv_row"] += 1; continue
        pairs = [("substance", norm(det["subtitle"]), norm(row["substance"])), ("notifier", norm(det["fields"].get("Notifier", {}).get("text")), norm(row["notifier"])),
                 ("intended_use", norm(det["fields"].get("Intended Use", {}).get("text")), norm(row["intended_use"])),
                 ("closure_date", iso_date(det["fields"].get("Date of closure", {}).get("text") or ""), iso_date(row["date_of_closure"] or ""))]
        raw_pairs = {"substance": (det["subtitle"], row["substance"]), "notifier": (det["fields"].get("Notifier", {}).get("text"), row["notifier"]),
                     "intended_use": (det["fields"].get("Intended Use", {}).get("text"), row["intended_use"]), "closure_date": (None, None)}
        for k, a, b in pairs:
            if a == b:
                agree[k + "_match"] += 1
            elif k != "closure_date" and norm(unicodedata.normalize("NFKC", raw_pairs[k][0] or "")) == norm(unicodedata.normalize("NFKC", raw_pairs[k][1] or "")):
                agree[k + "_superscript_or_subscript_lost_in_one_source"] += 1
                ex.setdefault(k + "_fmt", []).append(p.stem)
            else:
                agree[k + "_differ"] += 1
                ex.setdefault(k, []).append(p.stem)
    rep["gras_csv_vs_detail"] = dict(agree)
    for k in ("substance", "notifier", "intended_use", "closure_date"):
        md.append("- %s: %d identical, %d identical except superscript/subscript formatting%s, %d genuinely differ%s" % (
            k, agree[k + "_match"], agree[k + "_superscript_or_subscript_lost_in_one_source"],
            (" (e.g. GRN %s)" % ", ".join(ex[k + "_fmt"][:5])) if ex.get(k + "_fmt") else "", agree[k + "_differ"], (" (e.g. GRN %s)" % ", ".join(ex[k][:5])) if ex.get(k) else ""))
    (C.REPORTS).mkdir(exist_ok=True)
    (C.REPORTS / "data_quality_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    (C.REPORTS / "data_quality_report.json").write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    log("\n".join(md))
    return rep


def _by_design(ds, f):
    # fields that do not exist for an inventory
    none_fields = {
        "cas_number": set(),
        "letter_url": set(),
        "notifier": {"FoodSubstances", "IndirectAdditives", "CEDI", "ColorAdditives", "SCOGS", "Postmarket", "ENV-FCN"},
        "date_received": {"FCN", "FCN-no-longer-effective", "ENV-FCN", "FoodSubstances", "IndirectAdditives", "CEDI", "ColorAdditives", "SCOGS", "TOR",
                          "RecycledPlastics", "Postmarket", "FinalRules", "FAP-CAP", "GenomeEditedPlants", "AnimalCellCultureFoods"},
    }
    return ds in none_fields.get(f, set())
