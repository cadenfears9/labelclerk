"""Polite, sequential fetcher for hfpappexternal.fda.gov (public, read-only).

Raw files land in data/raw/:
  listing/<SET>.html      showAll=true HTML listing (all 18 sets)
  csv/<SET>.csv           bulk export bytes (only when the export is a real CSV)
  detail/GRASNotices/<id>.html   GRAS detail pages (carry notice + letter links)
  manifest.json           per-run metadata + per-record listing hashes (drives incremental refresh)
"""
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import config as C
from .htmlparse import parse_listing, listing_meta, cell_text

_last = [0.0]


def _get(url, tries=4):
    wait = C.REQUEST_DELAY - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": C.USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
                _last[0] = time.time()
                return r.status, dict(r.headers), body
        except urllib.error.HTTPError as e:
            err = e
            if e.code in (404, 410):
                _last[0] = time.time()
                return e.code, dict(e.headers), b""
        except Exception as e:  # network hiccup
            err = e
        time.sleep(2 ** (i + 1))
    raise RuntimeError("fetch failed: %s (%s)" % (url, err))


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def looks_like_csv(body):
    head = body[:400].decode("cp1252", errors="replace").lstrip()
    return head.startswith("Downloaded from") or (head[:1] in ('"', "=") or ("," in head.split("\n")[0] and "<" not in head[:50]))


def row_hash(cells):
    return hashlib.sha1("\x1f".join(cell_text(c) + "\x1e" + ",".join(l["href"] for l in c["links"]) for c in cells).encode()).hexdigest()


def check_updates(log=print):
    """Cheap monthly probe: 18 listing requests; compare FDA's 'Page Last Updated' and record counts with the last build."""
    import sqlite3
    db = sqlite3.connect(C.DB_PATH)
    prev = {r[0]: (r[1], r[2]) for r in db.execute("SELECT dataset, fda_last_updated, fda_records_found FROM datasets")}
    changed = []
    for s in C.DATASETS:
        st, hdr, body = _get(C.LISTING_URL.format(set=s))
        m = listing_meta(body.decode("utf-8", errors="replace"))
        old = prev.get(s)
        # CSV 'Last updated' is m/d/yyyy, page footer is mm/dd/yyyy: compare as dates
        def d(x):
            try:
                mo, da, yr = x.split("/"); return (int(yr), int(mo), int(da))
            except Exception:
                return x
        diff = old is None or d(old[0]) != d(m["page_last_updated"]) or old[1] != m["records_found"]
        log("%-30s FDA updated %-10s records %-5s %s" % (s, m["page_last_updated"], m["records_found"], "CHANGED (was %s / %s)" % old if diff else "unchanged"))
        if diff:
            changed.append(s)
    log("datasets changed since last build: %s" % (changed or "none"))
    return changed


def fetch_all(use_cache=False, only=None, details=True, log=print):
    raw = C.RAW
    for sub in ("listing", "csv", "detail/GRASNotices"):
        (raw / sub).mkdir(parents=True, exist_ok=True)
    mpath = raw / "manifest.json"
    old = json.loads(mpath.read_text()) if mpath.exists() else {}
    man = {"started_at": now_iso(), "sets": {}, "detail_hashes": {}, "requests": 0, "notes": []}
    sets = [s for s in C.DATASETS if not only or s in only]

    for s in sets:
        info = {}
        lpath = raw / "listing" / (s + ".html")
        if use_cache and lpath.exists():
            body = lpath.read_bytes(); info["listing_fetched_at"] = old.get("sets", {}).get(s, {}).get("listing_fetched_at")
        else:
            st, hdr, body = _get(C.LISTING_URL.format(set=s)); man["requests"] += 1
            if st != 200:
                raise RuntimeError("listing %s -> HTTP %s" % (s, st))
            lpath.write_bytes(body); info["listing_fetched_at"] = now_iso()
        meta = listing_meta(body.decode("utf-8", errors="replace"))
        info.update(meta)
        cpath = raw / "csv" / (s + ".csv")
        if use_cache and cpath.exists():
            info["format"] = "csv"; info["csv_fetched_at"] = old.get("sets", {}).get(s, {}).get("csv_fetched_at")
        else:
            if cpath.exists():
                cpath.unlink()
            st, hdr, body = _get(C.CSV_URL.format(set=s)); man["requests"] += 1
            if st == 200 and looks_like_csv(body) and not body.lstrip().startswith(b"<"):
                cpath.write_bytes(body); info["format"] = "csv"; info["csv_fetched_at"] = now_iso()
                info["csv_bytes"] = len(body)
            else:
                info["format"] = "html"; info["csv_note"] = "export is not a CSV (HTTP %s, starts %r); HTML listing used" % (st, body[:20])
        man["sets"][s] = info
        log("%-30s %-5s records_found=%s updated=%s" % (s, info["format"], info.get("records_found"), info.get("page_last_updated")))

    # GRAS detail pages (notice + letter links, correspondence). Incremental via listing-row hash.
    if details and "GRASNotices" in sets:
        html_text = (raw / "listing" / "GRASNotices.html").read_text(encoding="utf-8", errors="replace")
        headers, body = parse_listing(html_text)
        prev = old.get("detail_hashes", {})
        n_fetch = 0
        for cells in body:
            gid = re.sub(r"\D", "", cell_text(cells[0]))
            h = row_hash(cells)
            man["detail_hashes"][gid] = h
            p = raw / "detail" / "GRASNotices" / (gid + ".html")
            if p.exists() and b'id="detailTable"' in p.read_bytes() and (use_cache or prev.get(gid) == h):
                continue
            # the server sometimes answers 200 with the portal landing page instead of the record: validate and retry
            for attempt in range(4):
                st, hdr, b = _get(C.RECORD_URL.format(set="GRASNotices", id=gid)); man["requests"] += 1
                if st == 200 and b'id="detailTable"' in b:
                    p.write_bytes(b); n_fetch += 1
                    break
                time.sleep(3 * (attempt + 1))
            else:
                if p.exists():
                    p.unlink()
                man["notes"].append("detail GRN %s: no record content after retries (HTTP %s)" % (gid, st))
            if n_fetch and n_fetch % 100 == 0:
                log("  ...%d GRAS detail pages fetched" % n_fetch)
        man["gras_detail_fetched_this_run"] = n_fetch
        log("GRAS detail pages fetched this run: %d (of %d records)" % (n_fetch, len(body)))
    man["finished_at"] = now_iso()
    mpath.write_text(json.dumps(man, indent=1))
    return man
