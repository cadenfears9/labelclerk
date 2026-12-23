"""Read-only query layer over data/fda.db shared by the REST API, the MCP server and the site generator."""
import json, re, sqlite3, threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "fda.db"

DISCLAIMER = ("Unofficial. Not affiliated with or endorsed by the U.S. Food and Drug Administration. "
              "Data is copied from FDA's public inventories and may lag or contain errors; always confirm against the linked FDA source.")
SOURCE = "https://www.hfpappexternal.fda.gov/scripts/fdcc/"
SUB_COLS = ["dataset", "record_id", "substance_name", "cas_number", "cas_source", "notifier", "other_names", "date_received",
            "date_decision", "status", "intended_use", "source_url", "letter_url", "letter_source_type", "notice_url",
            "inventory_last_updated", "fetched_at"]
MAX_LIMIT = 100
_local = threading.local()


def reset_conn():
    c = getattr(_local, "c", None)
    if c is not None:
        try:
            c.close()
        except Exception:
            pass
        _local.c = None
    _local.db_path = None


def conn():
    c = getattr(_local, "c", None)
    p = str(DB_PATH)
    if c is None or getattr(_local, "db_path", None) != p:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
        c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, check_same_thread=False)
        c.row_factory = sqlite3.Row
        _local.c = c
        _local.db_path = p
    return c


def _rows(sql, args=()):
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def has_table(name):
    return bool(conn().execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def build_info():
    return {r["key"]: r["value"] for r in _rows("SELECT key, value FROM build_info")}


def datasets():
    out = []
    for r in _rows("SELECT dataset, table_name, title, source_url, listing_url, format, fda_last_updated, fda_records_found, rows_loaded, fetched_at FROM datasets ORDER BY dataset"):
        out.append({"dataset": r["dataset"], "title": r["title"], "records": r["rows_loaded"], "fda_records_found": r["fda_records_found"],
                    "fda_page_last_updated": r["fda_last_updated"], "fetched_at": r["fetched_at"], "source_url": r["source_url"],
                    "format": r["format"]})
    return out


def dataset_names():
    return [r["dataset"] for r in _rows("SELECT dataset FROM datasets ORDER BY dataset")]


def meta(extra=None):
    bi = build_info()
    m = {"disclaimer": DISCLAIMER, "source": SOURCE, "data_built_at": bi.get("built_at"),
         "letters_extracted_at": bi.get("letters_extracted_at")}
    if extra:
        m.update(extra)
    return m


def norm_grn(v):
    if v is None:
        return None
    m = re.search(r"(\d+)", str(v))
    return str(int(m.group(1))) if m else None


def search(q=None, name=None, cas=None, grn=None, dataset=None, notifier=None, status=None, date_from=None, date_to=None,
           date_field="decision", sort="relevance", limit=20, offset=0):
    where, args = [], []
    if q:
        where.append("(substance_name LIKE ? OR other_names LIKE ? OR cas_number = ? OR notifier LIKE ? OR record_id = ?)")
        like = "%" + q.strip() + "%"
        args += [like, like, q.strip(), like, q.strip()]
    if name:
        where.append("(substance_name LIKE ? OR other_names LIKE ?)"); args += ["%" + name + "%"] * 2
    if cas:
        where.append("cas_number = ?"); args.append(cas.strip())
    if grn:
        g = norm_grn(grn)
        if g is None:
            raise ValueError("grn must contain a number, e.g. 1232 or GRN 001232")
        where.append("dataset = 'GRASNotices' AND record_id = ?"); args.append(g)
    if dataset:
        ds = [d.strip() for d in str(dataset).split(",") if d.strip()]
        known = set(dataset_names())
        bad = [d for d in ds if d not in known]
        if bad:
            raise ValueError("unknown dataset(s): %s. Use list_datasets / GET /v1/datasets for valid names." % ", ".join(bad))
        where.append("dataset IN (%s)" % ",".join("?" * len(ds))); args += ds
    if notifier:
        where.append("notifier LIKE ?"); args.append("%" + notifier + "%")
    if status:
        where.append("status LIKE ?"); args.append("%" + status + "%")
    col = {"decision": "date_decision", "received": "date_received"}.get(date_field)
    if col is None:
        raise ValueError("date_field must be 'decision' or 'received'")
    for v, op in ((date_from, ">="), (date_to, "<=")):
        if v:
            if not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", v):
                raise ValueError("dates must be YYYY, YYYY-MM or YYYY-MM-DD")
            where.append("%s IS NOT NULL AND %s %s ?" % (col, col, op)); args.append(v if op == ">=" else v + "\uffff")
    limit = max(1, min(int(limit or 20), MAX_LIMIT)); offset = max(0, int(offset or 0))
    w = (" WHERE " + " AND ".join(where)) if where else ""
    order = {"relevance": "CASE WHEN substance_name LIKE ? THEN 0 ELSE 1 END, length(substance_name), dataset, record_id",
             "date_desc": col + " IS NULL, " + col + " DESC, dataset, record_id",
             "date_asc": col + " IS NULL, " + col + " ASC, dataset, record_id",
             "name": "substance_name COLLATE NOCASE, dataset"}.get(sort)
    if order is None:
        raise ValueError("sort must be relevance, date_desc, date_asc or name")
    oargs = [(q or name or "").strip() + "%"] if sort == "relevance" else []
    total = conn().execute("SELECT COUNT(*) FROM substances" + w, args).fetchone()[0]
    rows = _rows("SELECT %s FROM substances%s ORDER BY %s LIMIT ? OFFSET ?" % (",".join(SUB_COLS), w, order), args + oargs + [limit, offset])
    return {"total": total, "limit": limit, "offset": offset, "results": rows}


def documents(dataset, record_id):
    return _rows("SELECT doc_type, label, url, source_type FROM documents WHERE dataset=? AND record_id=? ORDER BY doc_type, url", (dataset, record_id))


def letters(grn, include_text=False, max_chars=20000):
    if not has_table("letters"):
        return []
    rows = _rows("SELECT grn, source_url, doc_label, format, letter_date, letter_date_source, fda_response, listing_status, subject, intended_use, conditions, "
                 "is_correction, pages, chars, needs_ocr, fetched_at, text FROM letters WHERE grn=? ORDER BY letter_date", (str(grn),))
    for r in rows:
        r["conditions"] = json.loads(r["conditions"] or "[]")
        r["is_correction"] = bool(r["is_correction"]); r["needs_ocr"] = bool(r["needs_ocr"])
        r["license_note"] = "FDA response letter: U.S. government work, public domain. Text extracted automatically; parsed fields are heuristic."
        if include_text:
            t = r["text"] or ""
            r["text"] = t[:max_chars]; r["text_truncated"] = len(t) > max_chars
        else:
            r.pop("text")
    return rows


def raw_row(dataset, record_id):
    t = conn().execute("SELECT table_name FROM datasets WHERE dataset=?", (dataset,)).fetchone()
    if not t:
        return None
    r = conn().execute('SELECT * FROM "%s" WHERE record_id=?' % t[0], (record_id,)).fetchone()
    if not r:
        return None
    d = dict(r); d.pop("row_hash", None)
    return d


def record(dataset, record_id, include_raw=True):
    r = _rows("SELECT %s FROM substances WHERE dataset=? AND record_id=?" % ",".join(SUB_COLS), (dataset, str(record_id)))
    if not r:
        return None
    out = {"record": r[0], "documents": documents(dataset, str(record_id))}
    if include_raw:
        out["original_fields"] = raw_row(dataset, str(record_id))
    if dataset == "GRASNotices":
        out["letters"] = letters(str(record_id))
    out["state_rules"] = state_rules_for_substance(cas_number=r[0].get("cas_number"), dataset=dataset, record_id=str(record_id))
    return out


def gras_notice(grn, include_letter_text=False, max_chars=20000):
    g = norm_grn(grn)
    if g is None:
        raise ValueError("grn must contain a number, e.g. 1232 or GRN 001232")
    rec = record("GRASNotices", g)
    if not rec:
        return None
    rec["grn"] = "GRN %06d" % int(g)
    rec["letters"] = letters(g, include_text=include_letter_text, max_chars=max_chars)
    rec["notes"] = []
    if int(g) <= 582:
        rec["notes"].append("FDA links this older letter only through its Archive-It web archive; the link is listed but the letter text is not stored.")
    if not rec["letters"] and rec["record"].get("letter_url") and int(g) > 582:
        rec["notes"].append("Letter text not extracted yet.")
    return rec


VALID_ENTITY_TYPES = ("substance", "letter", "document", "dataset", "state_law")
VALID_CHANGES = ("added", "changed", "removed")


def change_events(limit=200, offset=0):
    if not has_table("change_events"):
        return []
    limit = max(1, min(int(limit or 200), 1000))
    offset = max(0, int(offset or 0))
    return _rows(
        "SELECT event_id, run_id, entity_type, entity_id, dataset, cas, grn, change, field, "
        "old_val, new_val, detected_at, source_url, as_of_date "
        "FROM change_events ORDER BY detected_at DESC, event_id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )


def refresh_runs(limit=20):
    if not has_table("refresh_runs"):
        return []
    limit = max(1, min(int(limit or 20), 200))
    return _rows(
        "SELECT run_id, started_at, finished_at, datasets_checked, datasets_changed, events, notes "
        "FROM refresh_runs ORDER BY started_at DESC LIMIT ?",
        (limit,),
    )


def recent_changes(since=None, dataset=None, limit=50, detail=None, cas=None, grn=None, entity_type=None, change=None, offset=0):
    try:
        limit = max(1, min(int(limit if limit not in (None, "") else 50), 500))
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer between 1 and 500")
    try:
        offset = int(offset if offset not in (None, "") else 0)
    except (TypeError, ValueError):
        raise ValueError("offset must be a non-negative integer")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    if detail not in (None, "", "summary", "fields"):
        raise ValueError("detail must be 'fields' or 'summary'")
    if entity_type not in (None, "") and entity_type not in VALID_ENTITY_TYPES:
        raise ValueError("entity_type must be one of: %s" % ", ".join(VALID_ENTITY_TYPES))
    if change not in (None, "") and change not in VALID_CHANGES:
        raise ValueError("change must be one of: %s" % ", ".join(VALID_CHANGES))
    if dataset:
        known = set(dataset_names())
        if dataset not in known:
            raise ValueError("unknown dataset: %s. Use list_datasets / GET /v1/datasets for valid names." % dataset)
    grn_norm = None
    if grn not in (None, ""):
        grn_norm = norm_grn(grn)
        if grn_norm is None:
            raise ValueError("grn must contain a number, e.g. 1232 or GRN 001232")

    latest = _rows("SELECT record_id AS grn, substance_name, notifier, date_decision, status, letter_url FROM substances "
                   "WHERE dataset='GRASNotices' AND date_decision IS NOT NULL ORDER BY date_decision DESC, CAST(record_id AS INTEGER) DESC LIMIT 10")

    use_ledger = (detail == "fields") or any(v not in (None, "") for v in (cas, grn_norm, entity_type, change))
    if use_ledger:
        if not has_table("change_events"):
            return {
                "detail": "fields",
                "total": 0,
                "limit": limit,
                "offset": offset,
                "changes": [],
                "note": "No change events recorded yet: the change ledger populates when a refresh build differs from the previous build.",
                "latest_gras_decisions": latest,
            }
        where, args = [], []
        if since:
            where.append("detected_at >= ?"); args.append(since)
        if dataset:
            where.append("dataset = ?"); args.append(dataset)
        if cas:
            where.append("cas = ?"); args.append(cas.strip())
        if grn_norm:
            where.append("grn = ?"); args.append(grn_norm)
        if entity_type:
            where.append("entity_type = ?"); args.append(entity_type)
        if change:
            where.append("change = ?"); args.append(change)
        w = (" WHERE " + " AND ".join(where)) if where else ""
        total = conn().execute("SELECT COUNT(*) FROM change_events" + w, args).fetchone()[0]
        ch = _rows(
            "SELECT event_id, run_id, entity_type, entity_id, dataset, cas, grn, change, field, "
            "old_val, new_val, detected_at, source_url, as_of_date "
            "FROM change_events%s ORDER BY detected_at DESC, event_id DESC LIMIT ? OFFSET ?" % w,
            args + [limit, offset],
        )
        note = None if ch else "No change events recorded yet: the change ledger populates when a refresh build differs from the previous build."
        return {
            "detail": "fields",
            "total": total,
            "limit": limit,
            "offset": offset,
            "changes": ch,
            "note": note,
            "latest_gras_decisions": latest,
        }

    where, args = [], []
    if since:
        where.append("run_at >= ?"); args.append(since)
    if dataset:
        where.append("dataset = ?"); args.append(dataset)
    w = (" WHERE " + " AND ".join(where)) if where else ""
    ch = _rows("SELECT run_at, dataset, record_id, change FROM change_log%s ORDER BY run_at DESC, dataset, record_id LIMIT ? OFFSET ?" % w, args + [limit, offset])
    note = None if ch else "No changes recorded yet: change_log fills when a refresh build differs from the previous build."
    return {"changes": ch, "note": note, "latest_gras_decisions": latest}


def export_rows(dataset):
    return _rows("SELECT %s FROM substances WHERE dataset=? ORDER BY record_id" % ",".join(SUB_COLS), (dataset,))


STATE_LAWS_DISCLAIMER = (
    "Unofficial reference lookup compiled from public FDA and state legislative records. "
    "Not legal counsel; always confirm current text and court status against the linked official source."
)


def state_rules_for_substance(cas_number=None, dataset=None, record_id=None):
    if not has_table("state_additive_rules"):
        return []
    where, args = [], []
    if cas_number:
        where.append("cas_number = ?")
        args.append(str(cas_number).strip())
    if dataset and record_id:
        where.append("matched_substance_id = ?")
        args.append("%s:%s" % (dataset, record_id))
    if not where:
        return []
    return _rows(
        "SELECT id, jurisdiction, state_code, bill_or_citation, title, status, effective_date, scope, "
        "substance_name, cas_number, matched_substance_id, source_url, status_as_of, summary "
        "FROM state_additive_rules WHERE " + " OR ".join(where) + " ORDER BY effective_date ASC, jurisdiction ASC",
        args,
    )


def state_laws(state=None, jurisdiction=None, cas=None, q=None, effective_before=None, effective_after=None, limit=100, offset=0):
    if not has_table("state_additive_rules"):
        return {
            "total": 0,
            "limit": int(limit or 100),
            "offset": int(offset or 0),
            "status_as_of": None,
            "disclaimer": STATE_LAWS_DISCLAIMER,
            "results": [],
        }
    where, args = [], []
    st = (state or jurisdiction or "").strip()
    if st:
        where.append("(lower(jurisdiction) = ? OR lower(state_code) = ?)")
        args += [st.lower(), st.lower()]
    if cas:
        where.append("cas_number = ?")
        args.append(cas.strip())
    if q:
        like = "%" + q.strip() + "%"
        where.append("(substance_name LIKE ? OR bill_or_citation LIKE ? OR title LIKE ? OR summary LIKE ? OR cas_number = ?)")
        args += [like, like, like, like, q.strip()]
    if effective_before:
        v = effective_before.strip()
        if not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", v):
            raise ValueError("effective_before must be YYYY, YYYY-MM or YYYY-MM-DD")
        where.append("effective_date <= ?")
        args.append(v + "\uffff" if len(v) < 10 else v)
    if effective_after:
        v = effective_after.strip()
        if not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", v):
            raise ValueError("effective_after must be YYYY, YYYY-MM or YYYY-MM-DD")
        where.append("effective_date >= ?")
        args.append(v)
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    w = (" WHERE " + " AND ".join(where)) if where else ""
    total = conn().execute("SELECT COUNT(*) FROM state_additive_rules" + w, args).fetchone()[0]
    rows = _rows(
        "SELECT id, jurisdiction, state_code, bill_or_citation, title, status, effective_date, scope, "
        "substance_name, cas_number, matched_substance_id, source_url, status_as_of, summary "
        "FROM state_additive_rules%s ORDER BY effective_date ASC, jurisdiction ASC, substance_name ASC LIMIT ? OFFSET ?" % w,
        args + [limit, offset],
    )
    bi = build_info()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "status_as_of": bi.get("state_laws_status_as_of") or (rows[0]["status_as_of"] if rows else None),
        "disclaimer": STATE_LAWS_DISCLAIMER,
        "results": rows,
    }


def catalysts(jurisdiction=None, cas=None, date_from=None, date_to=None, limit=50):
    if not has_table("regulatory_catalysts"):
        return {"total": 0, "status_as_of": None, "disclaimer": STATE_LAWS_DISCLAIMER, "results": []}
    where, args = [], []
    if jurisdiction:
        where.append("lower(jurisdiction) LIKE ?")
        args.append("%" + jurisdiction.strip().lower() + "%")
    if date_from:
        v = date_from.strip()
        if not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", v):
            raise ValueError("date_from must be YYYY, YYYY-MM or YYYY-MM-DD")
        where.append("catalyst_date >= ?")
        args.append(v)
    if date_to:
        v = date_to.strip()
        if not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", v):
            raise ValueError("date_to must be YYYY, YYYY-MM or YYYY-MM-DD")
        where.append("catalyst_date <= ?")
        args.append(v + "\uffff" if len(v) < 10 else v)
    limit = max(1, min(int(limit or 50), 200))
    w = (" WHERE " + " AND ".join(where)) if where else ""
    rows = _rows(
        "SELECT id, catalyst_date, jurisdiction, title, citation, affected_substances_json, source_url, status_as_of, summary "
        "FROM regulatory_catalysts%s ORDER BY catalyst_date ASC LIMIT ?" % w,
        args + [limit],
    )
    out = []
    cas_clean = cas.strip() if cas else None
    for r in rows:
        subs = json.loads(r.pop("affected_substances_json") or "[]")
        r["affected_substances"] = subs
        if cas_clean and not any((s.get("cas_number") or "") == cas_clean for s in subs):
            continue
        out.append(r)
    bi = build_info()
    return {
        "total": len(out),
        "status_as_of": bi.get("state_laws_status_as_of") or (out[0]["status_as_of"] if out else None),
        "disclaimer": STATE_LAWS_DISCLAIMER,
        "results": out,
    }


def substance_by_id(substance_id):
    """Resolve a substance by 'Dataset:record_id', CAS number, or record_id, enriched with state_rules."""
    sid = (substance_id or "").strip()
    if not sid:
        return None
    if ":" in sid:
        ds, rid = sid.split(":", 1)
        rec = record(ds, rid)
        if rec:
            rec["id"] = "%s:%s" % (ds, rid)
        return rec
    if re.fullmatch(r"\d{2,7}-\d{2}-\d", sid):
        rows = _rows("SELECT %s FROM substances WHERE cas_number=? ORDER BY dataset, record_id" % ",".join(SUB_COLS), (sid,))
        if not rows:
            return None
        return {
            "id": sid,
            "cas_number": sid,
            "record": rows[0],
            "records": rows,
            "state_rules": state_rules_for_substance(cas_number=sid),
        }
    rows = _rows("SELECT %s FROM substances WHERE record_id=? ORDER BY dataset, record_id" % ",".join(SUB_COLS), (sid,))
    if not rows:
        return None
    r0 = rows[0]
    rec = record(r0["dataset"], r0["record_id"])
    if rec:
        rec["id"] = "%s:%s" % (r0["dataset"], r0["record_id"])
    return rec
