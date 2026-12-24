"""FDA New Dietary Ingredient Notification (NDIN) list: fetch, parse, repair, load, diff.

Phase 1 only: FDA's public summary list (NDIN number, report number, ingredient name, firm,
submission date, FDA response date, FDA's regulations.gov hyperlink). Separate tables
(ndi_notifications, ndi_meta) so supplement notifications never mix into the 18 food inventories.

Sources:
  landing page  https://www.fda.gov/food/new-dietary-ingredient-ndi-notification-process/submitted-75-day-premarket-notifications-new-dietary-ingredients
  XLSX / PDF    linked from the landing page ("Download List of NDINs"); the /media/<id> numbers change
                when FDA replaces the files, so they are discovered from the page on every fetch.

Load from local files (deterministic):  python3 run_pipeline.py ndi --use-cache
Fetch current files from FDA first:     python3 run_pipeline.py ndi
"""
import datetime as dt
import hashlib
import html as htmlmod
import json
import re
import sqlite3
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "fda.db"
RAW_DIR = ROOT / "data" / "raw" / "ndi"
LANDING_URL = ("https://www.fda.gov/food/new-dietary-ingredient-ndi-notification-process/"
               "submitted-75-day-premarket-notifications-new-dietary-ingredients")
BACKGROUND_URL = ("https://www.fda.gov/food/new-dietary-ingredient-ndi-notification-process/"
                  "new-dietary-ingredients-dietary-supplements-background-industry")
FDA_BASE = "https://www.fda.gov"
USER_AGENT = "LabelClerk/0.3 (+https://labelclerk.com; read-only refresh of FDA public NDIN list)"
DATASET = "NDINotifications"

SCHEMA = """
CREATE TABLE IF NOT EXISTS ndi_notifications (
  ndin INTEGER PRIMARY KEY,
  report_no_regulations_gov TEXT,
  ingredient_name TEXT,
  firm TEXT,
  date_submission TEXT,
  date_submission_raw TEXT,
  date_fda_response TEXT,
  date_fda_response_raw TEXT,
  regulations_gov_url TEXT,
  link_status TEXT NOT NULL,
  data_quality_flags TEXT NOT NULL DEFAULT '[]',
  name_match_substance_ids TEXT NOT NULL DEFAULT '[]',
  source_row INTEGER,
  row_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ndi_name ON ndi_notifications(ingredient_name);
CREATE INDEX IF NOT EXISTS ix_ndi_firm ON ndi_notifications(firm);
CREATE INDEX IF NOT EXISTS ix_ndi_resp ON ndi_notifications(date_fda_response);
CREATE TABLE IF NOT EXISTS ndi_meta (key TEXT PRIMARY KEY, value TEXT);
"""

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}
FORMULA_RE = re.compile(r"^=|\[\d+\][^!]*!")


def _clean(v):
    if v is None:
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s or None


def is_broken_formula(v):
    return isinstance(v, str) and bool(FORMULA_RE.search(v.strip()))


# ---------------------------------------------------------------- XLSX (stdlib)
def _col_index(ref):
    letters = re.match(r"[A-Z]+", ref).group(0)
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def read_xlsx(path):
    """Return list of dicts: excel_row, ndin, report_no, name, firm, submission, response, link.
    Date cells come back as datetime.date when they are real Excel dates, else as the stored text."""
    z = zipfile.ZipFile(path)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in root.findall("m:si", NS):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % NS["m"])))
    styles = ET.fromstring(z.read("xl/styles.xml"))
    date_fmts = {14, 15, 16, 17, 22, 27, 30, 36, 50, 57}
    for nf in styles.findall("m:numFmts/m:numFmt", NS):
        code = nf.get("formatCode", "")
        if re.search(r"[dmy]", re.sub(r'"[^"]*"|\[[^\]]*\]', "", code), re.I):
            date_fmts.add(int(nf.get("numFmtId")))
    xf_is_date = []
    for xf in styles.findall("m:cellXfs/m:xf", NS):
        xf_is_date.append(int(xf.get("numFmtId", "0")) in date_fmts)
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    date1904 = (wb.find("m:workbookPr", NS) is not None and wb.find("m:workbookPr", NS).get("date1904") in ("1", "true"))
    sheet = wb.find("m:sheets/m:sheet", NS)
    rid = sheet.get("{%s}id" % NS["r"])
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    target = next(r.get("Target") for r in rels.findall("pr:Relationship", NS) if r.get("Id") == rid)
    sheet_path = target.lstrip("/") if target.startswith("/") else "xl/" + target
    ws = ET.fromstring(z.read(sheet_path))
    links = {}
    rels_path = sheet_path.rsplit("/", 1)[0] + "/_rels/" + sheet_path.rsplit("/", 1)[1] + ".rels"
    if rels_path in z.namelist():
        srels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read(rels_path)).findall("pr:Relationship", NS)}
        for hl in ws.findall("m:hyperlinks/m:hyperlink", NS):
            ref = hl.get("ref")
            tgt = srels.get(hl.get("{%s}id" % NS["r"]))
            if tgt:
                if hl.get("location"):
                    tgt += "#" + hl.get("location")
                links[ref] = tgt   # verbatim, as stored by FDA
    epoch = dt.datetime(1904, 1, 1) if date1904 else dt.datetime(1899, 12, 30)
    rows = []
    for row in ws.findall("m:sheetData/m:row", NS):
        rnum = int(row.get("r"))
        cells = {}
        for c in row.findall("m:c", NS):
            ref = c.get("r")
            ci = _col_index(ref)
            t = c.get("t")
            v = c.find("m:v", NS)
            if t == "s" and v is not None:
                val = shared[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter("{%s}t" % NS["m"]))
            elif t in ("str", "e"):
                val = v.text if v is not None else None
            elif t == "b":
                val = v.text if v is not None else None
            elif v is None or v.text is None:
                val = None
            else:
                try:
                    num = float(v.text)
                except ValueError:
                    val = v.text
                else:
                    sidx = int(c.get("s", "0"))
                    if sidx < len(xf_is_date) and xf_is_date[sidx]:
                        val = (epoch + dt.timedelta(days=num)).date()
                    else:
                        val = int(num) if num.is_integer() else num
            f = c.find("m:f", NS)
            formula = None
            if f is not None and f.text and is_broken_formula("=" + f.text.strip()):
                # External-workbook reference (e.g. [1]Sheet1!B621). The file keeps Excel's last cached
                # result in <v>; expose the formula text only when no cached result exists.
                formula = "=" + f.text.strip()
                if val is None or val == "":
                    val = formula
            cells[ci] = (val, links.get(ref), formula)
        rows.append((rnum, cells))
    if not rows:
        return []
    header = {i: (_clean(v[0]) or "").lower() for i, v in rows[0][1].items()}
    out = []
    for rnum, cells in rows[1:]:
        vals = [cells.get(i, (None, None, None)) for i in range(6)]
        if all(v[0] in (None, "") for v in vals):
            continue
        ndin = vals[0][0]
        out.append({
            "excel_row": rnum,
            "ndin": int(ndin) if isinstance(ndin, (int, float)) else _clean(ndin),
            "report_no": vals[1][0],
            "name": vals[2][0],
            "firm": vals[3][0],
            "submission": vals[4][0],
            "response": vals[5][0],
            "link": vals[0][1],
            "formulas": {k: vals[i][2] for i, k in enumerate(("ndin", "report_no", "name", "firm", "submission", "response")) if vals[i][2]},
        })
    return out


# ---------------------------------------------------------------- PDF (pdftotext -bbox)
def read_pdf_rows(pdf_path):
    """Parse FDA's PDF list by word positions. Returns {ndin: {report_no, name, firm, submission, response}}."""
    xml = subprocess.run(["pdftotext", "-bbox", str(pdf_path), "-"], check=True, capture_output=True).stdout.decode("utf-8")
    pages = xml.split("<page ")[1:]
    all_lines = []   # (page, y, words)
    anchors = []     # index into all_lines of lines carrying an NDIN number
    for pi, p in enumerate(pages):
        words = [(float(a), float(b), float(c), htmlmod.unescape(w))
                 for a, b, c, d, w in re.findall(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', p)]
        lines = {}
        for x0, y0, x1, w in words:
            key = next((k for k in lines if abs(k - y0) < 2.5), None)
            lines.setdefault(key if key is not None else y0, []).append((x0, x1, w))
        for y in sorted(lines):
            if y > 555 or y < 100:
                continue
            L = sorted(lines[y])
            idx = len(all_lines)
            all_lines.append((pi, y, L))
            if any(t[0] < 80 and t[2].isdigit() for t in L):
                anchors.append(idx)
    # Assign every line to the vertically nearest anchor line (wrapped text sits above and below its row).
    groups = {a: [] for a in anchors}
    for i, (pi, y, L) in enumerate(all_lines):
        best, bestd = None, None
        for a in anchors:
            api, ay, _ = all_lines[a]
            d = abs(api - pi) * 10000 + abs(ay - y)
            if bestd is None or d < bestd:
                best, bestd = a, d
        if best is not None:
            groups[best].append(i)
    records = {}
    for a in anchors:
        nd = int(next(t[2] for t in all_lines[a][2] if t[0] < 80 and t[2].isdigit()))
        rec = records.setdefault(nd, {"report_no": [], "name": [], "firm": [], "submission": [], "response": []})
        for i in sorted(groups[a]):
            cols = {"report_no": [], "name": [], "firm": [], "submission": [], "response": []}
            for x0, x1, w in all_lines[i][2]:
                if x0 < 80:
                    continue
                if x0 < 168:
                    cols["report_no"].append(w)
                elif x0 < 490:
                    cols["name"].append(w)
                elif x0 < 632:
                    cols["firm"].append(w)
                elif x0 < 705:
                    cols["submission"].append(w)
                else:
                    cols["response"].append(w)
            for k, v in cols.items():
                if v:
                    rec[k].append(" ".join(v))
    out = {}
    for nd, rec in records.items():
        out[nd] = {k: _clean(" ".join(rec[k])) for k in ("report_no", "name", "firm", "submission", "response")}
    return out


# ---------------------------------------------------------------- dates
def normalize_date(v):
    """Return (iso_or_none, raw_text_or_none, malformed_bool). Never guesses a corrected date."""
    if v is None or v == "":
        return None, None, False
    if isinstance(v, dt.datetime):
        return v.date().isoformat(), v.date().isoformat(), False
    if isinstance(v, dt.date):
        return v.isoformat(), v.isoformat(), False
    s = str(v).strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        try:
            d = dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
            return d.isoformat(), s, False
        except ValueError:
            return None, s, True
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return s, s, False
    return None, s, True


# ---------------------------------------------------------------- build records
def _name_norm(s):
    s = (s or "").lower().replace("\u2122", "").replace("\u00ae", "")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _same_value(key, cached, pdf_v):
    if key in ("submission", "response"):
        a = normalize_date(cached)
        b = normalize_date(pdf_v)
        return (a[0] or a[1]) == (b[0] or b[1])
    n = lambda x: re.sub(r"\s+", "", str(x or "")).lower()
    return n(cached) == n(pdf_v)


def build_records(xlsx_path, pdf_path=None, log=print):
    rows = read_xlsx(xlsx_path)
    pdf_rows = None
    repaired = []
    recs = []
    seen = set()
    for r in rows:
        ndin = r["ndin"]
        if not isinstance(ndin, int):
            raise ValueError("NDIN number is not an integer in Excel row %s: %r" % (r["excel_row"], ndin))
        if ndin in seen:
            raise ValueError("duplicate NDIN %s" % ndin)
        seen.add(ndin)
        flags = []
        vals = {}
        formulas = r.get("formulas") or {}
        for key in ("report_no", "name", "firm", "submission", "response"):
            v = r[key]
            broken = key in formulas or is_broken_formula(v)
            if not broken:
                vals[key] = v
                continue
            cached = None if is_broken_formula(v) else v
            pdf_v = None
            if pdf_path:
                if pdf_rows is None:
                    pdf_rows = read_pdf_rows(pdf_path)
                pdf_v = (pdf_rows.get(ndin) or {}).get(key)
                if pdf_v and is_broken_formula(pdf_v):
                    pdf_v = None
            chosen = None
            if pdf_v:
                if cached is not None and not _same_value(key, cached, pdf_v):
                    raise ValueError("NDIN %s: cached value %r for %s disagrees with the FDA PDF value %r" % (ndin, cached, key, pdf_v))
                chosen = pdf_v if cached is None else cached
                if "repaired_from_pdf" not in flags:
                    flags.append("repaired_from_pdf")
            elif cached is not None:
                chosen = cached
                if "repaired_from_xlsx_cached_value" not in flags:
                    flags.append("repaired_from_xlsx_cached_value")
            else:
                raise ValueError("NDIN %s has a broken Excel formula in %s with no cached value, and the FDA PDF did not supply it" % (ndin, key))
            vals[key] = chosen
            repaired.append((ndin, key))
        sub_iso, sub_raw, sub_bad = normalize_date(vals["submission"])
        res_iso, res_raw, res_bad = normalize_date(vals["response"])
        if sub_bad:
            flags.append("malformed_submission_date")
        if res_bad:
            flags.append("malformed_response_date")
        link = r["link"] if r["link"] else None
        if link is None:
            flags.append("no_regulations_gov_link")
        report = _clean(vals["report_no"])
        rec = {
            "ndin": ndin,
            "report_no_regulations_gov": report,
            "ingredient_name": _clean(vals["name"]),
            "firm": _clean(vals["firm"]),
            "date_submission": sub_iso,
            "date_submission_raw": sub_raw,
            "date_fda_response": res_iso,
            "date_fda_response_raw": res_raw,
            "regulations_gov_url": link,
            "link_status": "linked" if link else "no_link",
            "data_quality_flags": flags,
            "source_row": r["excel_row"],
        }
        recs.append(rec)
    recs.sort(key=lambda x: x["ndin"])
    return recs, repaired


def _row_hash(rec):
    keys = ("ndin", "report_no_regulations_gov", "ingredient_name", "firm", "date_submission", "date_submission_raw",
            "date_fda_response", "date_fda_response_raw", "regulations_gov_url")
    return hashlib.sha256(json.dumps([rec[k] for k in keys], ensure_ascii=False).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- landing page discovery
def parse_landing(html_text):
    """Return {content_current_as_of, content_current_as_of_display, xlsx_url, pdf_url} from FDA's list page."""
    out = {}
    m = re.search(r"Content current as of:.*?datetime=\"(\d{4}-\d{2}-\d{2})[^\"]*\"[^>]*>([^<]*)<", html_text, re.S)
    if m:
        out["content_current_as_of"] = m.group(1)
        out["content_current_as_of_display"] = m.group(2).strip()
    else:
        m = re.search(r"Content current as of:\s*(?:<[^>]+>\s*)*(\d{2}/\d{2}/\d{4})", html_text)
        if m:
            mm, dd, yy = m.group(1).split("/")
            out["content_current_as_of"] = "%s-%s-%s" % (yy, mm, dd)
            out["content_current_as_of_display"] = m.group(1)
    for href, title in re.findall(r'href="([^"]*?/media/\d+/download[^"]*)"[^>]*title="([^"]*)"', html_text):
        url = href if href.startswith("http") else FDA_BASE + htmlmod.unescape(href)
        if title.lower().endswith(".xlsx") and "xlsx_url" not in out:
            out["xlsx_url"] = url
            out["xlsx_filename"] = title
        elif title.lower().endswith(".pdf") and "pdf_url" not in out:
            out["pdf_url"] = url
            out["pdf_filename"] = title
    return out


def _get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), dict(r.headers)


def fetch_sources(raw_dir=None, log=print):
    """Discover current XLSX/PDF links on FDA's list page and download them into raw_dir."""
    raw = Path(raw_dir) if raw_dir else RAW_DIR
    raw.mkdir(parents=True, exist_ok=True)
    page, _ = _get(LANDING_URL)
    (raw / "fda_ndi_list.html").write_bytes(page)
    info = parse_landing(page.decode("utf-8", "replace"))
    if not info.get("xlsx_url"):
        raise RuntimeError("Could not find the XLSX download link on FDA's NDIN list page")
    time.sleep(1)
    x, xh = _get(info["xlsx_url"])
    (raw / "ndin.xlsx").write_bytes(x)
    if info.get("pdf_url"):
        time.sleep(1)
        p, _ = _get(info["pdf_url"])
        (raw / "ndin.pdf").write_bytes(p)
    info["fetched_at"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    info["xlsx_last_modified"] = xh.get("Last-Modified")
    (raw / "fetch_meta.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    if log:
        log("ndi: fetched %s (content current as of %s)" % (info["xlsx_url"], info.get("content_current_as_of_display")))
    return info


# ---------------------------------------------------------------- load + diff
DIFF_FIELDS = ("report_no_regulations_gov", "ingredient_name", "firm", "date_submission", "date_submission_raw",
               "date_fda_response", "date_fda_response_raw", "regulations_gov_url")


def _exact_name_matches(conn, recs):
    """Exact normalized name matches against substances.substance_name / other_names. Name match only."""
    try:
        rows = conn.execute("SELECT dataset, record_id, substance_name, other_names FROM substances").fetchall()
    except sqlite3.Error:
        return 0
    idx = {}
    for ds, rid, name, other in rows:
        for cand in [name] + re.split(r"[;|]", other or ""):
            k = _name_norm(cand)
            if len(k) >= 3:
                idx.setdefault(k, set()).add("%s:%s" % (ds, rid))
    n = 0
    for r in recs:
        ids = sorted(idx.get(_name_norm(r["ingredient_name"]), set()))
        r["name_match_substance_ids"] = ids
        if ids:
            n += 1
    return n


def _has_table(conn, name):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def load_into_db(db_path=None, raw_dir=None, xlsx_path=None, pdf_path=None, log=print, min_rows=1000):
    db = Path(db_path) if db_path else DEFAULT_DB
    raw = Path(raw_dir) if raw_dir else RAW_DIR
    xlsx = Path(xlsx_path) if xlsx_path else raw / "ndin.xlsx"
    pdf = Path(pdf_path) if pdf_path else raw / "ndin.pdf"
    if not xlsx.is_file():
        raise FileNotFoundError("NDI XLSX not found: %s" % xlsx)
    recs, repaired = build_records(xlsx, pdf if pdf.is_file() else None, log=log)
    if len(recs) < min_rows:
        raise RuntimeError("NDI list has only %d rows (< %d); refusing to load a possibly truncated file" % (len(recs), min_rows))

    meta = {}
    fm = raw / "fetch_meta.json"
    if fm.is_file():
        meta.update(json.loads(fm.read_text(encoding="utf-8")))
    page = raw / "fda_ndi_list.html"
    if page.is_file():
        meta.update({k: v for k, v in parse_landing(page.read_text(encoding="utf-8", errors="replace")).items() if v})
    if "fetched_at" not in meta:
        meta["fetched_at"] = dt.datetime.fromtimestamp(xlsx.stat().st_mtime, dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    as_of = meta.get("content_current_as_of")
    as_of_disp = meta.get("content_current_as_of_display") or (
        "%s/%s/%s" % (as_of[5:7], as_of[8:10], as_of[0:4]) if as_of else None)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    conn = sqlite3.connect(db)
    try:
        conn.executescript(SCHEMA)
        from . import ledger
        ledger.ensure_schema(conn)
        prev = {}
        prev_meta = dict(conn.execute("SELECT key, value FROM ndi_meta").fetchall())
        for row in conn.execute("SELECT ndin, %s FROM ndi_notifications" % ",".join(DIFF_FIELDS)):
            prev[row[0]] = dict(zip(DIFF_FIELDS, row[1:]))
        matched = _exact_name_matches(conn, recs)

        events = []
        if prev:
            cur = {r["ndin"]: r for r in recs}
            for nd in sorted(set(cur) - set(prev)):
                r = cur[nd]
                events.append(("added", nd, None, None, "%s | %s" % (r["ingredient_name"], r["firm"])))
            for nd in sorted(set(prev) - set(cur)):
                p = prev[nd]
                events.append(("removed", nd, None, "%s | %s" % (p["ingredient_name"], p["firm"]), None))
            for nd in sorted(set(prev) & set(cur)):
                for f in DIFF_FIELDS:
                    ov, nv = prev[nd][f], cur[nd][f]
                    if (ov or None) != (nv or None):
                        events.append(("changed", nd, f, ov, nv))
            if prev_meta.get("content_current_as_of") and as_of and prev_meta.get("content_current_as_of") != as_of:
                events.append(("changed", None, "content_current_as_of", prev_meta.get("content_current_as_of"), as_of))

        conn.execute("DELETE FROM ndi_notifications")
        for r in recs:
            conn.execute(
                "INSERT INTO ndi_notifications (ndin, report_no_regulations_gov, ingredient_name, firm, date_submission, "
                "date_submission_raw, date_fda_response, date_fda_response_raw, regulations_gov_url, link_status, "
                "data_quality_flags, name_match_substance_ids, source_row, row_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["ndin"], r["report_no_regulations_gov"], r["ingredient_name"], r["firm"], r["date_submission"],
                 r["date_submission_raw"], r["date_fda_response"], r["date_fda_response_raw"], r["regulations_gov_url"],
                 r["link_status"], json.dumps(r["data_quality_flags"]), json.dumps(r.get("name_match_substance_ids") or []),
                 r["source_row"], _row_hash(r)))

        repaired_ndins = sorted({nd for nd, _ in repaired})
        malformed = sorted(r["ndin"] for r in recs if any(f.startswith("malformed") for f in r["data_quality_flags"]))
        nolink = sum(1 for r in recs if r["link_status"] == "no_link")
        new_meta = {
            "dataset": DATASET,
            "title": "FDA New Dietary Ingredient Notifications (NDINs), 1995 to present",
            "scope": "dietary supplements",
            "source_url": LANDING_URL,
            "source_file_url": meta.get("xlsx_url") or "",
            "source_pdf_url": meta.get("pdf_url") or "",
            "source_file_name": meta.get("xlsx_filename") or "",
            "content_current_as_of": as_of or "",
            "content_current_as_of_display": as_of_disp or "",
            "fetched_at": meta["fetched_at"],
            "loaded_at": now,
            "rows_loaded": str(len(recs)),
            "rows_repaired_from_pdf": str(len(repaired_ndins)),
            "repaired_ndins": json.dumps(repaired_ndins),
            "malformed_date_ndins": json.dumps(malformed),
            "rows_without_link": str(nolink),
            "exact_name_matches": str(matched),
            "xlsx_sha256": hashlib.sha256(xlsx.read_bytes()).hexdigest(),
            "first_loaded_at": prev_meta.get("first_loaded_at") or now,
        }
        conn.execute("DELETE FROM ndi_meta")
        conn.executemany("INSERT INTO ndi_meta VALUES (?,?)", list(new_meta.items()))

        if events:
            run_id = "ndi-" + now.replace("-", "").replace(":", "")
            next_id = (conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM change_events").fetchone()[0]) + 1
            for i, (chg, nd, field, ov, nv) in enumerate(events):
                conn.execute(
                    "INSERT INTO change_events (event_id, run_id, entity_type, entity_id, dataset, cas, grn, change, field, "
                    "old_val, new_val, detected_at, source_url, as_of_date, prev_hash, new_hash) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (next_id + i, run_id, "ndi_notification", "NDINotifications:%s" % nd if nd is not None else "NDINotifications",
                     DATASET, None, None, chg, field, None if ov is None else str(ov), None if nv is None else str(nv),
                     now, LANDING_URL, as_of, None, None))
        conn.commit()
    finally:
        conn.close()
    res = {"rows_loaded": len(recs), "repaired_from_pdf": repaired_ndins, "malformed_dates": malformed,
           "rows_without_link": nolink, "exact_name_matches": matched, "content_current_as_of": as_of,
           "previous_rows": len(prev), "change_events": len(events)}
    if log:
        log("ndi: " + json.dumps(res))
    return res


def carry_forward(old_db_path, new_db_path):
    """Copy ndi_notifications + ndi_meta from the previous DB into a freshly rebuilt DB (used by build.py)."""
    old_db_path, new_db_path = Path(old_db_path), Path(new_db_path)
    if not old_db_path.is_file():
        return 0
    old = sqlite3.connect(old_db_path)
    try:
        if not _has_table(old, "ndi_notifications"):
            return 0
        rows = old.execute("SELECT * FROM ndi_notifications").fetchall()
        meta = old.execute("SELECT key, value FROM ndi_meta").fetchall() if _has_table(old, "ndi_meta") else []
    finally:
        old.close()
    new = sqlite3.connect(new_db_path)
    try:
        new.executescript(SCHEMA)
        new.execute("DELETE FROM ndi_notifications")
        if rows:
            new.executemany("INSERT INTO ndi_notifications VALUES (%s)" % ",".join("?" * len(rows[0])), rows)
        new.execute("DELETE FROM ndi_meta")
        new.executemany("INSERT INTO ndi_meta VALUES (?,?)", meta)
        new.commit()
    finally:
        new.close()
    return len(rows)


if __name__ == "__main__":
    load_into_db()
