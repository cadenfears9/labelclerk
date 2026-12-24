"""Build data/fda.db from data/raw: one table per inventory + documents + unified substances."""
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone

from . import config as C
from . import ledger
from .common import first_cas, iso_date, source_type
from .csvparse import clean_value
from .load import load_dataset, gras_detail_docs, norm

DOC_OVERRIDE_BY_COL = {  # (dataset, listing column index) -> doc_type
    ("NewProteinConsultations", 3): "npc_submission",
    ("NewProteinConsultations", 4): "fda_letter",
}


def pdf_suffix(s):
    return re.sub(r"\s*\(\s*in pdf\s*\)\s*$", "", s or "", flags=re.I).strip()


GRAS_CANON = {}


def canon_gras_status(raw):
    if not raw:
        return None
    s = pdf_suffix(raw)
    return GRAS_CANON.get(s.lower(), s)


def first(*vals):
    for v in vals:
        if v:
            return v
    return None


def join_nonempty(*vals, sep=" | "):
    out = [v for v in vals if v]
    return sep.join(out) if out else None


# ---- unified mapping per dataset: row dict -> fields -------------------------------------------
def u_gras(r):
    return dict(name=r["substance"], cas=first_cas(r["substance"]), notifier=r["notifier"],
                received=iso_date(r["date_of_filing"]), decision=iso_date(r["date_of_closure"]),
                status=canon_gras_status(r["fda_s_letter"]), use=r["intended_use"])

def u_fcn(r):
    rep = r["fcs_replaced_by"]
    status = "Effective" if not rep else re.sub(r"(?i)^replaced by fcn\s*", "Replaced by FCN ", rep)
    return dict(name=r["food_contact_substance"], cas=first_cas(r["food_contact_substance"]), notifier=r["notifier"],
                decision=iso_date(r["effective_date"]), status=status, use=r["intended_use"])

def u_fnle(r):
    return dict(name=r["no_longer_effective_food_contact_substance"], cas=first_cas(r["no_longer_effective_food_contact_substance"]),
                notifier=r["manufacturer_supplier"], decision=iso_date(r["date_no_longer_effective"]),
                status=join_nonempty("No longer effective", r["basis"], sep=": "))

def u_env(r):
    nm = first(r["food_contact_substance"], r["food_contact_substance_for_fcns_that_have_been_replaced_by_a_newer_fcn"])
    return dict(name=nm, cas=first_cas(nm), status=r["fda_decision"], use=None)

def u_fs(r):
    return dict(name=r["substance"], cas=first_cas(r["cas_reg_no_or_other_id"]), cas_src="column", other=r["other_names"], use=r["used_for_technical_effect"])

def u_ia(r):
    return dict(name=r["substance"], cas=first_cas(r["cas_registry_no_or_other_id"]), cas_src="column")

def u_cedi(r):
    return dict(name=r["substance"], cas=first_cas(r["cas_reg_no_or_other_id"]), cas_src="column", decision=iso_date(r["calculation_update_date"]))

def u_color(r):
    return dict(name=r["color"], cas=first_cas(r["cas_reg_no_or_other_id_code"]), cas_src="column", other=r["other_names"],
                status=r["status"], use=join_nonempty(r["use"], ("Former use: " + r["former_use"]) if r["former_use"] else None, r["restrictions"]))

def u_scogs(r):
    t = r["scogs_type_of_conclusion"]
    return dict(name=r["gras_substance"], cas=first_cas(r["cas_reg_no_or_other_id_code"]), cas_src="column", other=r["other_names"],
                decision=iso_date(r["year_of_report"]), status=("SCOGS conclusion type " + t) if t and t[0].isdigit() else t)

def u_tor(r):
    return dict(name=r["food_contact_substance"], cas=first_cas(r["food_contact_substance"]), notifier=r["requestor"], use=r["use_limitations"],
                status="Threshold of Regulation exemption")

def u_rp(r):
    return dict(name=r["polymer"], notifier=r["company"], decision=iso_date(r["date_of_nol"]), use=r["use_limitations"], status=None)

def u_pm(r):
    others = [r["other_name%02d" % i] for i in range(1, 15)]
    dates = sorted(d for d in (iso_date(r.get(k)) for k in ["datememo1", "dateaction1"]) if d)
    return dict(name=r["substance"], cas=first_cas(r["cas_reg_no"]), cas_src="column", other=" | ".join(o for o in others if o) or None,
                decision=dates[0] if dates else None, status=first(r["typeaction1"], "Post-market determination: not GRAS"))

def u_fr(r):
    return dict(name=r["subject_additive_and_intended_use"], notifier=r["petitioner"], decision=iso_date(r["date_first_final_rule_or_order"]),
                status="Final rule/order")

def u_fap(r):
    return dict(name=r["title"], notifier=r["petitioner"], status=r["status"])

def u_npc(r):
    return dict(name=r["protein"], notifier=r["developer"], received=iso_date(r["date_received"]), decision=iso_date(r["date_completed"]),
                status="Withdrawn without prejudice" if r["withdrawn_without_prejudice"] else None)

def u_npvc(r):
    return dict(name=join_nonempty(r["food"], r["designation"], sep=" - "), notifier=r["developer_name"],
                received=iso_date(r["date_of_submission"]), decision=iso_date(r["date_of_fda_letter_completion"]),
                use=join_nonempty(r["trait_1"], r["c_2nd_trait"], r["c_3rd_trait"]))

def u_gep(r):
    return dict(name=r["plant"], notifier=r["developer"], decision=iso_date(r["date_of_meeting"]), use=r["intended_use"],
                status="Premarket meeting held")

def u_acc(r):
    return dict(name=r["food"], notifier=r["sponsor"], decision=iso_date(r["date_of_fda_response"]))

UNIFY = {"GRASNotices": u_gras, "FCN": u_fcn, "FCN-no-longer-effective": u_fnle, "ENV-FCN": u_env, "FoodSubstances": u_fs,
         "IndirectAdditives": u_ia, "CEDI": u_cedi, "ColorAdditives": u_color, "SCOGS": u_scogs, "TOR": u_tor,
         "RecycledPlastics": u_rp, "Postmarket": u_pm, "FinalRules": u_fr, "FAP-CAP": u_fap, "NewProteinConsultations": u_npc,
         "NewPlantVarietyConsultations": u_npvc, "GenomeEditedPlants": u_gep, "AnimalCellCultureFoods": u_acc}

SCHEMA_UNIFIED = """
CREATE TABLE substances (
  dataset TEXT NOT NULL, record_id TEXT NOT NULL,
  substance_name TEXT, cas_number TEXT, cas_source TEXT,
  notifier TEXT, other_names TEXT,
  date_received TEXT, date_decision TEXT, status TEXT, intended_use TEXT,
  source_url TEXT, letter_url TEXT, letter_source_type TEXT, notice_url TEXT,
  inventory_last_updated TEXT, fetched_at TEXT, row_hash TEXT,
  PRIMARY KEY (dataset, record_id)
);
CREATE INDEX idx_sub_cas ON substances(cas_number);
CREATE INDEX idx_sub_name ON substances(substance_name COLLATE NOCASE);
CREATE INDEX idx_sub_dataset ON substances(dataset);
"""

SCHEMA_OTHER = """
CREATE TABLE datasets (
  dataset TEXT PRIMARY KEY, table_name TEXT, title TEXT, source_url TEXT, listing_url TEXT, export_url TEXT,
  format TEXT, fda_last_updated TEXT, fda_records_found INTEGER, rows_loaded INTEGER, csv_rows INTEGER,
  fetched_at TEXT, notes TEXT, stats_json TEXT
);
CREATE TABLE documents (
  dataset TEXT NOT NULL, record_id TEXT, doc_type TEXT, label TEXT, url TEXT NOT NULL, source_type TEXT,
  found_in TEXT, fetched_at TEXT, url_raw TEXT
);
CREATE INDEX idx_doc_rec ON documents(dataset, record_id);
CREATE TABLE change_log (run_at TEXT, dataset TEXT, record_id TEXT, change TEXT);
CREATE TABLE build_info (key TEXT PRIMARY KEY, value TEXT);
"""


def build(log=print, run_id=None):
    man = json.loads((C.RAW / "manifest.json").read_text())
    C.DATA.mkdir(exist_ok=True)
    tmp = C.DB_PATH.with_suffix(".db.tmp")
    if tmp.exists():
        tmp.unlink()
    db = sqlite3.connect(tmp)
    db.executescript(SCHEMA_UNIFIED + SCHEMA_OTHER)
    ledger.ensure_schema(db)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_id = run_id or ledger.make_run_id(now)

    # canonical GRAS response casing: most common spelling wins
    datasets = {s: load_dataset(s, man) for s in C.DATASETS}
    from collections import Counter
    cnt = Counter(pdf_suffix(r["fda_s_letter"]) for r in datasets["GRASNotices"]["rows"] if r["fda_s_letter"])
    for k, _ in cnt.most_common():
        GRAS_CANON.setdefault(k.lower(), k)

    gdocs, gdetails = gras_detail_docs(man)
    all_docs = []
    for s, d in datasets.items():
        for doc in d["docs"]:
            doc["fetched_at"] = d["fetched_at"]
            all_docs.append(doc)
    for doc in gdocs:
        doc["fetched_at"] = man["started_at"]
        all_docs.append(doc)

    # fix doc types for listing columns we override, and for SCOGS (by URL kind)
    for doc in all_docs:
        if doc["dataset"] == "SCOGS":
            doc["doc_type"] = {"archive_it": "scogs_report_page", "ntis": "ntis_report_search"}.get(doc["source_type"], doc["doc_type"])
    # de-duplicate docs
    seen, docs = set(), []
    for doc in all_docs:
        k = (doc["dataset"], doc["record_id"], doc["doc_type"], doc["url"])
        if k in seen:
            continue
        seen.add(k); docs.append(doc)
    # normalise GRAS doc types
    for doc in docs:
        if doc["dataset"] == "GRASNotices":
            dt = doc["doc_type"]
            if dt.startswith("fda_s_letter"):
                doc["doc_type"] = "fda_letter"
            elif dt.startswith("gras_notice"):
                doc["doc_type"] = "notice"
            elif re.fullmatch(r"part_\d+", dt):
                doc["doc_type"] = "notice"
            elif dt.startswith("additional_correspondence") or dt.startswith("date_additional"):
                doc["doc_type"] = "additional_correspondence"
    for doc in docs:
        if doc["dataset"] == "NewProteinConsultations":
            doc["doc_type"] = {"date_received_npc_submission": "npc_submission", "date_completed_letter": "fda_letter"}.get(doc["doc_type"], doc["doc_type"])

    doc_idx = {}
    for doc in docs:
        doc_idx.setdefault((doc["dataset"], doc["record_id"]), []).append(doc)

    def pick(dataset, rid, types):
        c = [x for x in doc_idx.get((dataset, rid), []) if x["doc_type"] in types]
        c.sort(key=lambda x: 0 if x["found_in"] == "listing" else 1)
        return c[0] if c else None

    env_names = {}
    for r in datasets["ENV-FCN"]["rows"]:
        env_names[r["_record_id"]] = first(r["food_contact_substance"], r["food_contact_substance_for_fcns_that_have_been_replaced_by_a_newer_fcn"])
    n_fcn_name_fallback = n_gras_filing_fallback = n_gras_use_from_detail = 0
    total_u = 0
    for s, d in datasets.items():
        table = d["table"]
        cols = d["cols"]
        coldefs = ", ".join('"%s" TEXT' % c for c in cols)
        db.execute('CREATE TABLE "%s" (record_id TEXT, html_id TEXT, %s, source_url TEXT, fetched_at TEXT, row_hash TEXT)' % (table, coldefs))
        db.execute('CREATE INDEX "idx_%s_rid" ON "%s"(record_id)' % (table, table))
        lm = d["listing_meta"]
        fda_updated = d["meta"].get("last_updated") or lm["page_last_updated"]
        ins, uni = [], []
        for r in d["rows"]:
            rid = r["_record_id"]
            if rid is None:
                rid = None
            src = C.RECORD_URL.format(set=s, id=r["_html_id"]) if r["_html_id"] else C.BASE + "index.cfm?set=" + s
            vals = [r[c] for c in cols]
            rh = hashlib.sha1("\x1f".join(v or "" for v in vals).encode()).hexdigest()
            ins.append([rid, r["_html_id"]] + vals + [src, d["fetched_at"], rh])
            u = UNIFY[s](r)
            if s == "FCN" and not u.get("name"):  # replaced FCNs carry their substance name only in the ENV-FCN inventory
                u["name"] = env_names.get(rid); u["cas"] = first_cas(u["name"])
                if u["name"]:
                    n_fcn_name_fallback += 1
            if s == "GRASNotices" and rid in gdetails:
                du = (gdetails[rid]["fields"].get("Intended Use") or {}).get("text")
                if du and du != u.get("use") and norm(du) != norm(u.get("use")):
                    # CSV export drops superscript/subscript markup (10<sup>9</sup> CFU -> 109); detail page keeps it
                    u["use"] = du; n_gras_use_from_detail += 1
            if s == "GRASNotices" and not u.get("received") and rid in gdetails:
                f = gdetails[rid]["fields"].get("Date of filing")
                dd = iso_date(f["text"]) if f else None
                if dd:
                    u["received"] = dd; n_gras_filing_fallback += 1
            cas = u.get("cas")
            cas_src = u.get("cas_src") or ("text" if cas else None)
            if cas and u.get("cas_src") is None:
                cas_src = "extracted_from_text"
            letter = pick(s, rid, {"fda_letter"}) if s in ("GRASNotices", "NewProteinConsultations") else None
            notice = pick(s, rid, {"notice"}) if s == "GRASNotices" else None
            if s == "GRASNotices":
                gh = rh
            uni.append([s, rid, u.get("name"), cas, cas_src, u.get("notifier"), u.get("other"), u.get("received"), u.get("decision"),
                        u.get("status"), u.get("use"), src, letter["url"] if letter else None, letter["source_type"] if letter else None,
                        notice["url"] if notice else None, fda_updated, d["fetched_at"], rh])
        db.executemany('INSERT INTO "%s" VALUES (%s)' % (table, ",".join("?" * (len(cols) + 5))), ins)
        db.executemany("INSERT INTO substances VALUES (%s)" % ",".join("?" * 18), uni)
        total_u += len(uni)
        db.execute("INSERT INTO datasets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            s, table, re.sub(r"^FDA ", "", clean_value(d["meta"].get("title") or d["title"]) or d["title"]), d["meta"].get("source_url") or C.BASE + "?set=" + s,
            C.LISTING_URL.format(set=s), C.CSV_URL.format(set=s) if d["format"] == "csv" else None, d["format"], fda_updated,
            lm["records_found"], len(d["rows"]), len(d["rows"]) if d["format"] == "csv" else None, d["fetched_at"],
            " || ".join(d["meta"].get("notes") or []) or None, json.dumps(d["stats"])))
        log("%-30s %-5s rows=%5d  FDA says %s" % (s, d["format"], len(d["rows"]), lm["records_found"]))
    db.executemany("INSERT INTO documents VALUES (?,?,?,?,?,?,?,?,?)",
                   [(x["dataset"], x["record_id"], x["doc_type"], x["label"], x["url"], x["source_type"], x["found_in"], x["fetched_at"], x.get("url_raw")) for x in docs])

    # change detection vs the previous database (append-only change_events + legacy change_log)
    if C.DB_PATH.exists():
        old = sqlite3.connect(C.DB_PATH)
        try:
            for row in old.execute("SELECT run_at, dataset, record_id, change FROM change_log"):
                db.execute("INSERT INTO change_log VALUES (?,?,?,?)", row)
        except sqlite3.Error:
            pass
        try:
            ledger.copy_prior_ledger(old, db)
            _, legacy_changes, _ = ledger.diff_substances(old, db, run_id=run_id, detected_at=now, started_at=now, log=log)
            if legacy_changes:
                db.executemany("INSERT INTO change_log VALUES (?,?,?,?)", legacy_changes)
            log("change_log: %d changes vs previous build" % len(legacy_changes))
        except sqlite3.Error as e:
            log("change_events diff skipped: %s" % e)
        # carry forward prior letters table so letters_extract can diff against it after DB replacement
        try:
            if old.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='letters'").fetchone():
                from . import letters_extract as LE
                db.executescript(LE.SCHEMA)
                lrows = old.execute("SELECT * FROM letters").fetchall()
                if lrows:
                    db.executemany("INSERT INTO letters VALUES (%s)" % ",".join("?" * len(lrows[0])), lrows)
        except sqlite3.Error:
            pass
        old.close()
    for k, v in {"built_at": now, "last_run_id": run_id, "pipeline": "fdaetl 0.1", "gras_detail_pages": str(len(gdetails)),
                 "source": C.BASE, "total_unified_rows": str(total_u),
                 "fcn_names_filled_from_env_fcn": str(n_fcn_name_fallback), "gras_filing_dates_filled_from_detail_pages": str(n_gras_filing_fallback),
                 "gras_intended_use_taken_from_detail_page": str(n_gras_use_from_detail)}.items():
        db.execute("INSERT INTO build_info VALUES (?,?)", (k, v))
    db.commit()
    db.close()
    try:  # keep the separate NDI notifications tables across full 18-inventory rebuilds
        from . import ndi
        n_ndi = ndi.carry_forward(C.DB_PATH, tmp)
        if n_ndi:
            log("ndi: carried forward %d NDI notifications" % n_ndi)
    except Exception as e:
        log("ndi carry-forward warning: %r" % e)
    tmp.replace(C.DB_PATH)
    from . import state_laws
    state_laws.load_into_db(db_path=C.DB_PATH, log=log)
    log("wrote %s (%d unified rows, %d documents)" % (C.DB_PATH, total_u, len(docs)))
    return run_id
