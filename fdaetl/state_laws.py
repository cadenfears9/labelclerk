"""Load primary-source US state food-additive rules and regulatory catalysts into data/fda.db.
Cross-links CAS numbers to existing FDA substance records so CAS <-> GRN <-> CFR <-> state-law queries work.
"""
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = Path(__file__).resolve().parent / "state_laws_data.json"
DEFAULT_DB = ROOT / "data" / "fda.db"

PREFERRED_DATASETS = (
    "FoodSubstances",
    "ColorAdditives",
    "GRASNotices",
    "SCOGS",
    "IndirectAdditives",
    "FinalRules",
)

SCHEMA = """
DROP TABLE IF EXISTS state_additive_rules;
DROP TABLE IF EXISTS regulatory_catalysts;

CREATE TABLE state_additive_rules (
  id TEXT PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  state_code TEXT NOT NULL,
  bill_or_citation TEXT NOT NULL,
  title TEXT NOT NULL,
  status TEXT NOT NULL,
  effective_date TEXT NOT NULL,
  scope TEXT NOT NULL,
  substance_name TEXT NOT NULL,
  cas_number TEXT,
  matched_substance_id TEXT,
  source_url TEXT NOT NULL,
  status_as_of TEXT NOT NULL,
  summary TEXT NOT NULL
);
CREATE INDEX ix_state_rules_juris ON state_additive_rules(jurisdiction);
CREATE INDEX ix_state_rules_code ON state_additive_rules(state_code);
CREATE INDEX ix_state_rules_cas ON state_additive_rules(cas_number);
CREATE INDEX ix_state_rules_eff ON state_additive_rules(effective_date);
CREATE INDEX ix_state_rules_sub ON state_additive_rules(matched_substance_id);

CREATE TABLE regulatory_catalysts (
  id TEXT PRIMARY KEY,
  catalyst_date TEXT NOT NULL,
  jurisdiction TEXT NOT NULL,
  title TEXT NOT NULL,
  citation TEXT NOT NULL,
  affected_substances_json TEXT NOT NULL,
  source_url TEXT NOT NULL,
  status_as_of TEXT NOT NULL,
  summary TEXT NOT NULL
);
CREATE INDEX ix_catalysts_date ON regulatory_catalysts(catalyst_date);
"""


def _resolve_substance_id(conn, cas_number, fallback_id=None):
    if cas_number:
        rows = conn.execute(
            "SELECT dataset, record_id FROM substances WHERE cas_number = ?",
            (cas_number,),
        ).fetchall()
        if rows:
            rank = {ds: i for i, ds in enumerate(PREFERRED_DATASETS)}
            rows.sort(key=lambda r: (rank.get(r[0], 99), r[0], r[1]))
            return "%s:%s" % (rows[0][0], rows[0][1])
    if fallback_id and ":" in fallback_id:
        ds, rid = fallback_id.split(":", 1)
        row = conn.execute(
            "SELECT dataset, record_id FROM substances WHERE dataset=? AND record_id=?",
            (ds, rid),
        ).fetchone()
        if row:
            return "%s:%s" % (row[0], row[1])
    return None


def load_into_db(db_path=None, data_file=None, log=print):
    db = Path(db_path) if db_path else DEFAULT_DB
    src = Path(data_file) if data_file else DATA_FILE
    payload = json.loads(src.read_text(encoding="utf-8"))
    conn = sqlite3.connect(db)
    try:
        conn.executescript(SCHEMA)
        matched = 0
        rules = payload.get("state_rules") or []
        for r in rules:
            sub_id = _resolve_substance_id(conn, r.get("cas_number"), r.get("fallback_substance_id"))
            if sub_id:
                matched += 1
            conn.execute(
                "INSERT INTO state_additive_rules "
                "(id, jurisdiction, state_code, bill_or_citation, title, status, effective_date, "
                " scope, substance_name, cas_number, matched_substance_id, source_url, status_as_of, summary) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["id"],
                    r["jurisdiction"],
                    r["state_code"],
                    r["bill_or_citation"],
                    r["title"],
                    r["status"],
                    r["effective_date"],
                    r["scope"],
                    r["substance_name"],
                    r.get("cas_number"),
                    sub_id,
                    r["source_url"],
                    r["status_as_of"],
                    r["summary"],
                ),
            )
        catalysts = payload.get("catalysts") or []
        for c in catalysts:
            conn.execute(
                "INSERT INTO regulatory_catalysts "
                "(id, catalyst_date, jurisdiction, title, citation, affected_substances_json, source_url, status_as_of, summary) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    c["id"],
                    c["catalyst_date"],
                    c["jurisdiction"],
                    c["title"],
                    c["citation"],
                    json.dumps(c.get("affected_substances") or [], ensure_ascii=False),
                    c["source_url"],
                    c["status_as_of"],
                    c["summary"],
                ),
            )
        conn.execute(
            "INSERT OR REPLACE INTO build_info VALUES (?, ?)",
            ("state_laws_status_as_of", payload.get("status_as_of", "")),
        )
        conn.commit()
    finally:
        conn.close()
    if log:
        log(
            "state_laws: loaded %d state rules (%d linked to FDA substances) and %d catalysts -> %s"
            % (len(rules), matched, len(catalysts), db)
        )
    return {"state_rules": len(rules), "matched_substances": matched, "catalysts": len(catalysts)}


if __name__ == "__main__":
    load_into_db()
