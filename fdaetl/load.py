"""Read raw files -> per-dataset tables (columns, rows, ids) + listing-derived documents."""
import json
import re
from urllib.parse import urljoin, parse_qs, urlparse

from . import config as C
from .common import snake, source_type, normalize_url
from .csvparse import parse_csv_bytes, clean_value
from .htmlparse import parse_listing, cell_text, listing_meta, squash, parse_detail

# HTML-only inventories (no usable CSV export): column names by listing position
HTML_COLS = {
    "FinalRules": ["date_first_final_rule_or_order", "petition_no", "petitioner", "subject_additive_and_intended_use", "cfr_sections", "cfr_sections_removed"],
    "FAP-CAP": ["petition_number", "status", "petitioner", "title"],
    "FCN-no-longer-effective": ["basis", "fcn_no", "no_longer_effective_food_contact_substance", "manufacturer_supplier", "date_no_longer_effective"],
    "AnimalCellCultureFoods": ["ccc_no", "food", "species_of_origin", "sponsor", "date_of_fda_response"],
}
# record id: ("col", <listing col idx>, <csv header>)  or ("html",) = id= param of the row's detail link
ID_SPEC = {
    "GRASNotices": ("col", 0, "GRAS Notice (GRN) No."),
    "FCN": ("col", 0, "FCN No"),
    "ENV-FCN": ("col", 0, "FCN No"),
    "FCN-no-longer-effective": ("col", 1, "fcn_no"),
    "TOR": ("col", 0, "File"),
    "GenomeEditedPlants": ("col", 0, "VPM No"),
    "AnimalCellCultureFoods": ("col", 0, "ccc_no"),
    "NewProteinConsultations": ("col", 0, "NPC No."),
    "RecycledPlastics": ("col", 0, "Recycle Number"),
    "SCOGS": ("col", 1, "SCOGS Report Number"),
    "FoodSubstances": ("html",), "IndirectAdditives": ("html",), "ColorAdditives": ("html",),
    "Postmarket": ("html",), "CEDI": ("html",), "NewPlantVarietyConsultations": ("html",),
    "FinalRules": ("html",), "FAP-CAP": ("html",),
}
# html-id sets whose CSV rows must be joined to listing rows: csv header idx -> listing col idx
JOIN_COLS = {
    "FoodSubstances": ([0, 1], [0, 1]), "IndirectAdditives": ([0, 1], [0, 1]), "ColorAdditives": ([0, 1], [0, 1]),
    "Postmarket": ([0, 1], [0, 1]), "CEDI": ([0, 1], [0, 1]), "NewPlantVarietyConsultations": ([0, 1, 2], [0, 1, 2]),
}
norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
NOT_DOC = ("ecfr.gov", "/scripts/fdcc/", "?set=", "index.cfm?set=")


def strip_sort(h):
    h = re.sub(r"\(sorted [^)]*\)", "", h)
    return squash(h).rstrip("*+†").strip()


def html_id(cells):
    for c in cells:
        for l in c["links"]:
            if l["href"].startswith("?set="):
                q = parse_qs(urlparse("x/" + l["href"]).query)
                if "id" in q:
                    return q["id"][0]
    return None


def listing_record_id(set_, cells):
    spec = ID_SPEC[set_]
    if set_ == "SCOGS":
        return cell_text(cells[1]).strip() + "|" + norm(cell_text(cells[0]))
    if spec[0] == "col":
        v = cell_text(cells[spec[1]]).strip()
        return re.sub(r"^GRN\s*", "", v) if set_ == "GRASNotices" else v
    return html_id(cells)


def docs_from_listing(set_, headers, body, fetched_at):
    docs = []
    for cells in body:
        rid = listing_record_id(set_, cells)
        for ci, c in enumerate(cells):
            for l in c["links"]:
                href = l["href"].strip()
                if any(x in href for x in NOT_DOC):
                    continue
                if not href.startswith("http"):
                    href = urljoin(C.BASE, href)
                raw_href, href = href, normalize_url(href)
                docs.append({"url_raw": raw_href if raw_href != href else None, "dataset": set_, "record_id": rid, "doc_type": snake(strip_sort(headers[ci]) if ci < len(headers) else "link", set()),
                             "label": squash(l["text"]), "url": href, "source_type": source_type(href), "found_in": "listing"})
    return docs


def load_dataset(set_, manifest):
    """-> dict(set, table, cols, rows(list of dict), meta, docs, listing_headers, listing_rows)"""
    table, title = C.DATASETS[set_]
    info = manifest["sets"][set_]
    lh = (C.RAW / "listing" / (set_ + ".html")).read_text(encoding="utf-8", errors="replace")
    headers, body = parse_listing(lh)
    headers = [strip_sort(h) for h in headers]
    lmeta = listing_meta(lh)
    out = {"set": set_, "table": table, "title": title, "format": info["format"], "listing_meta": lmeta,
           "fetched_at": info.get("csv_fetched_at") if info["format"] == "csv" else info.get("listing_fetched_at"),
           "listing_headers": headers, "listing_rows": body, "stats": {}, "meta": {}}
    spec = ID_SPEC[set_]
    if info["format"] == "csv":
        p = parse_csv_bytes((C.RAW / "csv" / (set_ + ".csv")).read_bytes())
        taken = set()
        cols = [snake(h, taken) for h in p["header"]]
        rows = [dict(zip(cols, r)) for r in p["rows"]]
        out.update(cols=cols, csv_header=p["header"], meta=p["meta"], stats=p["stats"])
        # ids
        if spec[0] == "col":
            idcol = cols[p["header"].index(spec[2])]
            for r in rows:
                r["_record_id"] = r[idcol]; r["_html_id"] = None
            # html id is the listing link id when present (same as record id for these sets)
            lk = {listing_record_id(set_, c): html_id(c) for c in body}
            for r in rows:
                r["_html_id"] = lk.get(r["_record_id"]) or None
        else:
            jc, jl = JOIN_COLS[set_]
            lk = {}
            for c in body:
                lk.setdefault(tuple(norm(cell_text(c[i])) for i in jl), []).append(html_id(c))
            used = {}
            for r in rows:
                key = tuple(norm(r[cols[i]]) for i in jc)
                cand = lk.get(key) or []
                n = used.get(key, 0); used[key] = n + 1
                hid = cand[n] if n < len(cand) else None
                r["_record_id"] = hid; r["_html_id"] = hid
        if set_ == "SCOGS":
            for r in rows:
                r["_record_id"] = r["scogs_report_number"] + "|" + norm(r["gras_substance"])
        out["rows"] = rows
    else:
        cols = HTML_COLS[set_]
        rows = []
        for c in body:
            r = {col: (cell_text(c[i]) or None) for i, col in enumerate(cols)}
            r["_html_id"] = html_id(c)
            rid = listing_record_id(set_, c) if spec[0] == "html" else r[spec[2]]
            r["_record_id"] = rid
            rows.append(r)
        out.update(cols=cols, csv_header=None, rows=rows)
        out["meta"] = {"last_updated": lmeta["page_last_updated"], "source_url": C.LISTING_URL.format(set=set_), "title": lmeta["title"]}
    out["docs"] = docs_from_listing(set_, headers, body, out["fetched_at"])
    return out


def gras_detail_docs(manifest):
    """Document links from GRAS detail pages (notice, letter, correspondence)."""
    docs, details = [], {}
    d = C.RAW / "detail" / "GRASNotices"
    for p in sorted(d.glob("*.html"), key=lambda x: int(x.stem)):
        det = parse_detail(p.read_text(encoding="utf-8", errors="replace"))
        grn = p.stem
        details[grn] = det
        for label in det["order"]:
            f = det["fields"][label]
            for l in f["links"]:
                href = l["href"].strip()
                if any(x in href for x in NOT_DOC):
                    continue
                raw_href, href = href, normalize_url(href)
                docs.append({"url_raw": raw_href if raw_href != href else None, "dataset": "GRASNotices", "record_id": grn, "doc_type": snake(re.sub(r" #\d+$", "", label), set()),
                             "label": squash(l["text"]), "url": href, "source_type": source_type(href), "found_in": "detail"})
    return docs, details
