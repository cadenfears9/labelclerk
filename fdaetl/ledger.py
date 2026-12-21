"""Append-only change ledger (change_events + refresh_runs) and field-level diffing for FDA inventories and GRAS letters."""
import json
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config as C

SCHEMA = """
CREATE TABLE IF NOT EXISTS change_events (
  event_id    INTEGER PRIMARY KEY,
  run_id      TEXT NOT NULL,
  entity_type TEXT NOT NULL,
  entity_id   TEXT NOT NULL,
  dataset     TEXT,
  cas         TEXT,
  grn         TEXT,
  change      TEXT NOT NULL,
  field       TEXT,
  old_val     TEXT,
  new_val     TEXT,
  detected_at TEXT NOT NULL,
  source_url  TEXT,
  as_of_date  TEXT,
  prev_hash   TEXT,
  new_hash    TEXT
);
CREATE INDEX IF NOT EXISTS idx_ce_detected ON change_events(detected_at);
CREATE INDEX IF NOT EXISTS idx_ce_cas ON change_events(cas);
CREATE INDEX IF NOT EXISTS idx_ce_grn ON change_events(grn);

CREATE TABLE IF NOT EXISTS refresh_runs (
  run_id TEXT PRIMARY KEY,
  started_at TEXT,
  finished_at TEXT,
  datasets_checked INTEGER,
  datasets_changed TEXT,
  events INTEGER,
  notes TEXT
);
"""

TRACKED_SUBSTANCE_FIELDS = (
    "substance_name",
    "cas_number",
    "notifier",
    "status",
    "date_received",
    "date_decision",
    "intended_use",
    "letter_url",
    "other_names",
)

TRACKED_LETTER_FIELDS = (
    "fda_response",
    "letter_date",
    "intended_use",
    "conditions",
    "is_correction",
)

MASS_CHANGE_RATIO = 0.20
MASS_CHANGE_MIN_ROWS = 10


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_run_id(started_at=None):
    if started_at:
        stamp = re.sub(r"[^0-9TZ]", "", started_at)[:16]
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return "%s-%s" % (stamp, uuid.uuid4().hex[:6])


def ensure_schema(con):
    con.executescript(SCHEMA)


def _has_table(con, name):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _norm_ws(val):
    if val is None:
        return None
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, int):
        return str(val)
    s = re.sub(r"\s+", " ", str(val)).strip()
    return s if s else None


def _norm_conditions(val):
    if val is None:
        return None
    try:
        parsed = json.loads(val) if isinstance(val, str) else val
        if isinstance(parsed, list):
            cleaned = [x for x in (_norm_ws(item) for item in parsed) if x is not None]
            return json.dumps(cleaned, ensure_ascii=False)
    except Exception:
        pass
    return _norm_ws(val)


def _str_or_none(val):
    if val is None:
        return None
    if isinstance(val, bool):
        return "1" if val else "0"
    return str(val)


def copy_prior_ledger(old_con, new_con):
    """Carry forward append-only change_events and refresh_runs verbatim from the previous DB."""
    ensure_schema(new_con)
    if _has_table(old_con, "change_events"):
        rows = old_con.execute(
            "SELECT event_id, run_id, entity_type, entity_id, dataset, cas, grn, change, field, "
            "old_val, new_val, detected_at, source_url, as_of_date, prev_hash, new_hash "
            "FROM change_events ORDER BY event_id"
        ).fetchall()
        new_con.executemany(
            "INSERT INTO change_events (event_id, run_id, entity_type, entity_id, dataset, cas, grn, "
            "change, field, old_val, new_val, detected_at, source_url, as_of_date, prev_hash, new_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    if _has_table(old_con, "refresh_runs"):
        runs = old_con.execute(
            "SELECT run_id, started_at, finished_at, datasets_checked, datasets_changed, events, notes "
            "FROM refresh_runs"
        ).fetchall()
        new_con.executemany(
            "INSERT OR IGNORE INTO refresh_runs "
            "(run_id, started_at, finished_at, datasets_checked, datasets_changed, events, notes) "
            "VALUES (?,?,?,?,?,?,?)",
            runs,
        )


def _next_event_id(con):
    row = con.execute("SELECT COALESCE(MAX(event_id), 0) FROM change_events").fetchone()
    return int(row[0]) + 1


def _raw_row_changed_meaningfully(old_con, new_con, table_name, record_id):
    """Return True if non-whitespace content in a per-inventory raw table changed (ignoring fetched_at and row_hash)."""
    if not table_name or not (_has_table(old_con, table_name) and _has_table(new_con, table_name)):
        return True
    old_cur = old_con.execute('SELECT * FROM "%s" WHERE record_id=?' % table_name, (record_id,))
    new_cur = new_con.execute('SELECT * FROM "%s" WHERE record_id=?' % table_name, (record_id,))
    old_r = old_cur.fetchone()
    new_r = new_cur.fetchone()
    if old_r is None or new_r is None:
        return True
    old_cols = [d[0] for d in old_cur.description]
    new_cols = [d[0] for d in new_cur.description]
    skip = {"fetched_at", "row_hash"}
    old_map = {c: _norm_ws(v) for c, v in zip(old_cols, old_r) if c not in skip}
    new_map = {c: _norm_ws(v) for c, v in zip(new_cols, new_r) if c not in skip}
    return old_map != new_map


def _load_substances_by_dataset(con):
    cols = (
        "dataset", "record_id", "substance_name", "cas_number", "notifier",
        "other_names", "date_received", "date_decision", "status", "intended_use",
        "source_url", "letter_url", "inventory_last_updated", "row_hash",
    )
    by_ds = {}
    for row in con.execute("SELECT %s FROM substances" % ",".join(cols)):
        d = dict(zip(cols, row))
        by_ds.setdefault(d["dataset"], {})[d["record_id"]] = d
    return by_ds


def _load_dataset_meta(con):
    meta = {}
    if _has_table(con, "datasets"):
        for ds, tbl, upd in con.execute("SELECT dataset, table_name, fda_last_updated FROM datasets"):
            meta[ds] = {"table_name": tbl, "fda_last_updated": upd}
    return meta


def diff_substances(
    old_con,
    new_con,
    run_id,
    detected_at,
    started_at=None,
    guard_ratio=MASS_CHANGE_RATIO,
    guard_min_rows=MASS_CHANGE_MIN_ROWS,
    log=print,
):
    """Compare old_con.substances vs new_con.substances, write append-only change_events + refresh_runs,
    and return (events_written, legacy_change_log_rows, warnings)."""
    ensure_schema(new_con)
    prev_by_ds = _load_substances_by_dataset(old_con) if _has_table(old_con, "substances") else {}
    cur_by_ds = _load_substances_by_dataset(new_con)
    ds_meta = _load_dataset_meta(new_con)
    old_ds_meta = _load_dataset_meta(old_con)

    all_datasets = sorted(set(prev_by_ds) | set(cur_by_ds))
    events_to_insert = []
    legacy_rows = []
    datasets_changed = []
    warnings = []

    for ds in all_datasets:
        prev_ds = prev_by_ds.get(ds, {})
        cur_ds = cur_by_ds.get(ds, {})
        as_of = (ds_meta.get(ds) or old_ds_meta.get(ds) or {}).get("fda_last_updated")
        table_name = (ds_meta.get(ds) or {}).get("table_name")

        ds_events = []
        ds_legacy = []
        removed_count = 0
        changed_records = 0

        for rid, cur in cur_ds.items():
            eid = "%s:%s" % (ds, rid)
            grn = rid if ds == "GRASNotices" else None
            rec_as_of = as_of or cur.get("inventory_last_updated")
            if rid not in prev_ds:
                ds_events.append((
                    run_id, "substance", eid, ds, cur.get("cas_number"), grn,
                    "added", None, None, _str_or_none(cur.get("substance_name")),
                    detected_at, cur.get("source_url"), rec_as_of,
                    None, cur.get("row_hash"),
                ))
                ds_legacy.append((detected_at, ds, rid, "added"))
            else:
                prev = prev_ds[rid]
                field_diffs = []
                for f in TRACKED_SUBSTANCE_FIELDS:
                    ov, nv = prev.get(f), cur.get(f)
                    if _norm_ws(ov) != _norm_ws(nv):
                        field_diffs.append((f, _str_or_none(ov), _str_or_none(nv)))

                if field_diffs:
                    changed_records += 1
                    cas = cur.get("cas_number") or prev.get("cas_number")
                    src = cur.get("source_url") or prev.get("source_url")
                    for f, ov, nv in field_diffs:
                        ds_events.append((
                            run_id, "substance", eid, ds, cas, grn,
                            "changed", f, ov, nv,
                            detected_at, src, rec_as_of,
                            prev.get("row_hash"), cur.get("row_hash"),
                        ))
                    ds_legacy.append((detected_at, ds, rid, "changed"))
                elif prev.get("row_hash") != cur.get("row_hash"):
                    if _raw_row_changed_meaningfully(old_con, new_con, table_name, rid):
                        changed_records += 1
                        cas = cur.get("cas_number") or prev.get("cas_number")
                        src = cur.get("source_url") or prev.get("source_url")
                        ds_events.append((
                            run_id, "substance", eid, ds, cas, grn,
                            "changed", "row", None, None,
                            detected_at, src, rec_as_of,
                            prev.get("row_hash"), cur.get("row_hash"),
                        ))
                        ds_legacy.append((detected_at, ds, rid, "changed"))

        for rid, prev in prev_ds.items():
            if rid not in cur_ds:
                removed_count += 1
                eid = "%s:%s" % (ds, rid)
                grn = rid if ds == "GRASNotices" else None
                rec_as_of = as_of or prev.get("inventory_last_updated")
                ds_events.append((
                    run_id, "substance", eid, ds, prev.get("cas_number"), grn,
                    "removed", None, _str_or_none(prev.get("substance_name")), None,
                    detected_at, prev.get("source_url"), rec_as_of,
                    prev.get("row_hash"), None,
                ))
                ds_legacy.append((detected_at, ds, rid, "removed"))

        prev_n = len(prev_ds)
        affected_n = removed_count + changed_records
        if prev_n >= guard_min_rows and (affected_n / float(prev_n)) > guard_ratio:
            msg = (
                "SANITY GUARD: dataset %s had %d/%d rows removed/changed (%.1f%% > %.0f%%); "
                "skipped %d events pending manual review"
                % (ds, affected_n, prev_n, 100.0 * affected_n / prev_n, 100.0 * guard_ratio, len(ds_events))
            )
            warnings.append(msg)
            log(msg)
            continue

        if ds_events:
            datasets_changed.append(ds)
            events_to_insert.extend(ds_events)
            legacy_rows.extend(ds_legacy)

    next_id = _next_event_id(new_con)
    numbered = [(next_id + i,) + ev for i, ev in enumerate(events_to_insert)]
    if numbered:
        new_con.executemany(
            "INSERT INTO change_events (event_id, run_id, entity_type, entity_id, dataset, cas, grn, "
            "change, field, old_val, new_val, detected_at, source_url, as_of_date, prev_hash, new_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            numbered,
        )

    finished_at = utc_now()
    notes = " | ".join(warnings) if warnings else None
    new_con.execute(
        "INSERT OR REPLACE INTO refresh_runs "
        "(run_id, started_at, finished_at, datasets_checked, datasets_changed, events, notes) "
        "VALUES (?,?,?,?,?,?,?)",
        (run_id, started_at or detected_at, finished_at, len(all_datasets),
         json.dumps(datasets_changed), len(numbered), notes),
    )
    log("change_events: %d substance events across %d changed datasets (warnings=%d)"
        % (len(numbered), len(datasets_changed), len(warnings)))
    return len(numbered), legacy_rows, warnings


def snapshot_letters(con):
    """Snapshot the existing letters table before rebuild. Returns None if no letters table exists."""
    if not _has_table(con, "letters"):
        return None
    cols = ("grn", "source_url", "doc_label", "fda_response", "letter_date", "intended_use", "conditions", "is_correction")
    out = {}
    for row in con.execute("SELECT %s FROM letters" % ",".join(cols)):
        d = dict(zip(cols, row))
        out[(str(d["grn"]), d["source_url"])] = d
    return out


def diff_letters(
    old_letters,
    new_con,
    run_id=None,
    detected_at=None,
    guard_ratio=MASS_CHANGE_RATIO,
    guard_min_rows=MASS_CHANGE_MIN_ROWS,
    log=print,
):
    """Diff old_letters snapshot against the rebuilt letters table in new_con, writing append-only change_events."""
    ensure_schema(new_con)
    if old_letters is None:
        return 0, []

    detected_at = detected_at or utc_now()
    run_id = run_id or make_run_id(detected_at)
    new_letters = snapshot_letters(new_con) or {}

    cas_by_grn = {}
    if _has_table(new_con, "substances"):
        for rid, cas in new_con.execute("SELECT record_id, cas_number FROM substances WHERE dataset='GRASNotices'"):
            cas_by_grn[str(rid)] = cas
    as_of = None
    if _has_table(new_con, "datasets"):
        row = new_con.execute("SELECT fda_last_updated FROM datasets WHERE dataset='GRASNotices'").fetchone()
        as_of = row[0] if row else None

    events = []
    removed_count = 0
    changed_count = 0

    for key, cur in new_letters.items():
        grn, url = key
        eid = "%s:%s" % (grn, url)
        cas = cas_by_grn.get(grn)
        if key not in old_letters:
            events.append((
                run_id, "letter", eid, "GRASNotices", cas, grn,
                "added", None, None, _str_or_none(cur.get("fda_response") or cur.get("doc_label")),
                detected_at, url, as_of, None, None,
            ))
        else:
            prev = old_letters[key]
            field_diffs = []
            for f in TRACKED_LETTER_FIELDS:
                ov, nv = prev.get(f), cur.get(f)
                if f == "conditions":
                    same = _norm_conditions(ov) == _norm_conditions(nv)
                else:
                    same = _norm_ws(ov) == _norm_ws(nv)
                if not same:
                    field_diffs.append((f, _str_or_none(ov), _str_or_none(nv)))
            if field_diffs:
                changed_count += 1
                for f, ov, nv in field_diffs:
                    events.append((
                        run_id, "letter", eid, "GRASNotices", cas, grn,
                        "changed", f, ov, nv,
                        detected_at, url, as_of, None, None,
                    ))

    for key, prev in old_letters.items():
        if key not in new_letters:
            removed_count += 1
            grn, url = key
            eid = "%s:%s" % (grn, url)
            cas = cas_by_grn.get(grn)
            events.append((
                run_id, "letter", eid, "GRASNotices", cas, grn,
                "removed", None, _str_or_none(prev.get("fda_response") or prev.get("doc_label")), None,
                detected_at, url, as_of, None, None,
            ))

    warnings = []
    prev_n = len(old_letters)
    affected_n = removed_count + changed_count
    if prev_n >= guard_min_rows and (affected_n / float(prev_n)) > guard_ratio:
        msg = (
            "SANITY GUARD: letters had %d/%d rows removed/changed (%.1f%% > %.0f%%); "
            "skipped %d letter events pending manual review"
            % (affected_n, prev_n, 100.0 * affected_n / prev_n, 100.0 * guard_ratio, len(events))
        )
        warnings.append(msg)
        log(msg)
        events = []

    next_id = _next_event_id(new_con)
    numbered = [(next_id + i,) + ev for i, ev in enumerate(events)]
    if numbered:
        new_con.executemany(
            "INSERT INTO change_events (event_id, run_id, entity_type, entity_id, dataset, cas, grn, "
            "change, field, old_val, new_val, detected_at, source_url, as_of_date, prev_hash, new_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            numbered,
        )

    existing_run = new_con.execute(
        "SELECT datasets_changed, events, notes FROM refresh_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    finished_at = utc_now()
    if existing_run:
        ds_ch = json.loads(existing_run[0] or "[]")
        if numbered and "GRASNotices" not in ds_ch:
            ds_ch.append("GRASNotices")
        total_ev = int(existing_run[1] or 0) + len(numbered)
        old_notes = existing_run[2]
        combined_notes = " | ".join(filter(None, [old_notes] + warnings)) or None
        new_con.execute(
            "UPDATE refresh_runs SET finished_at=?, datasets_changed=?, events=?, notes=? WHERE run_id=?",
            (finished_at, json.dumps(ds_ch), total_ev, combined_notes, run_id),
        )
    else:
        ds_ch = ["GRASNotices"] if numbered else []
        notes = " | ".join(warnings) if warnings else None
        new_con.execute(
            "INSERT INTO refresh_runs (run_id, started_at, finished_at, datasets_checked, datasets_changed, events, notes) "
            "VALUES (?,?,?,?,?,?,?)",
            (run_id, detected_at, finished_at, 1, json.dumps(ds_ch), len(numbered), notes),
        )

    log("change_events: %d letter events (warnings=%d)" % (len(numbered), len(warnings)))
    return len(numbered), warnings


def save_snapshot(db_path=None, run_id=None, snapshots_dir=None, keep_days=365, log=print):
    """Copy the built SQLite DB to data/snapshots/fda-<run_id>.db and prune snapshots older than keep_days."""
    src = Path(db_path or C.DB_PATH)
    if not src.exists():
        return None
    sdir = Path(snapshots_dir or (src.parent / "snapshots"))
    sdir.mkdir(parents=True, exist_ok=True)
    rid = run_id or make_run_id()
    safe_rid = re.sub(r"[^A-Za-z0-9._-]", "_", rid)
    dest = sdir / ("fda-%s.db" % safe_rid)
    shutil.copy2(src, dest)
    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
    pruned = 0
    for p in sdir.glob("fda-*.db"):
        if p == dest:
            continue
        mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        if mtime < cutoff:
            p.unlink()
            pruned += 1
    log("snapshot saved: %s (pruned %d older than %dd)" % (dest, pruned, keep_days))
    return dest
