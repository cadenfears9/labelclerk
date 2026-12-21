"""Day 2: extract text + key fields from downloaded FDA GRAS response letters into the 'letters' table of data/fda.db.

Rerunnable on whatever data/raw/letters/ holds so far (python3 run_pipeline.py letters-extract).
FDA response letters are US-government works (public domain), so their extracted text is stored.
Field parsing is heuristic; the raw text is always kept so it can be re-parsed.
"""
import html, json, re, sqlite3, subprocess, shutil
from datetime import datetime, timezone
from . import config as C
from . import ledger
from .letters_fetch import OUT, INDEX, canon, load_index

MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
MNUM = {m: i for i, m in enumerate(MONTHS.split("|"), 1)}

RESPONSE_PATTERNS = [
    ("ceased to evaluate", r"cease[ds]? (?:to )?evaluat|ceased our evaluation|stopped (?:our )?evaluat"),
    ("insufficient basis", r"(?:does|do) not provide (?:a )?(?:sufficient )?basis for|not provide a sufficient basis|insufficient basis"),
    ("no questions", r"(?:we|fda|agency) (?:has|have) no questions|no questions at this time"),
    ("withdrawn", r"withdr[ae]w[n]? (?:the|its|your) notice|request(?:ed)? (?:that we|to) withdraw"),
]

SCHEMA = """
CREATE TABLE letters (
  grn TEXT NOT NULL, source_url TEXT NOT NULL, doc_label TEXT, file TEXT, format TEXT,
  letter_date TEXT, letter_date_source TEXT, fda_response TEXT, listing_status TEXT,
  subject TEXT, intended_use TEXT, conditions TEXT, is_correction INTEGER,
  pages INTEGER, chars INTEGER, needs_ocr INTEGER, text TEXT, fetched_at TEXT, extracted_at TEXT,
  PRIMARY KEY (grn, source_url)
);
CREATE INDEX idx_letters_grn ON letters(grn);
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pdf_text(path):
    out = subprocess.run(["pdftotext", "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=120)
    txt = out.stdout.decode("utf-8", "replace")
    pages = None
    info = subprocess.run(["pdfinfo", str(path)], capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
    m = re.search(r"Pages:\s+(\d+)", info)
    if m:
        pages = int(m.group(1))
    return txt, pages


def ocr_pdf(path):
    """OCR via tesseract only if installed (it is not on this box as of 2026-12-13)."""
    if not (shutil.which("tesseract") and shutil.which("pdftoppm")):
        return None
    import tempfile, glob, os
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(["pdftoppm", "-r", "200", "-png", str(path), os.path.join(d, "p")], check=True, timeout=600)
        parts = []
        for img in sorted(glob.glob(os.path.join(d, "p*.png"))):
            parts.append(subprocess.run(["tesseract", img, "-"], capture_output=True, timeout=300).stdout.decode("utf-8", "replace"))
        return "\f".join(parts)


def html_text(raw):
    s = raw.decode("utf-8", "replace")
    m = re.search(r'<article[^>]*>(.*?)</article>', s, re.S) or re.search(r'<main[^>]*>(.*?)</main>', s, re.S)
    body = m.group(1) if m else s
    body = re.sub(r"(?is)<(script|style|nav|aside|footer)[^>]*>.*?</\1>", " ", body)
    body = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h\d>|</li>|</tr>", "\n", body)
    body = re.sub(r"<[^>]+>", " ", body)
    body = html.unescape(body)
    body = re.sub(r"[ \t\xa0]+", " ", body)
    body = re.sub(r"\n\s*\n+", "\n\n", body)
    return body.strip()


def flat(t):
    return re.sub(r"\s+", " ", t.replace("\u2010", "-").replace("\u00ad", "")).strip()


def parse_date(text):
    m = re.search(r"Date:\s*(\d{4})\.(\d{2})\.(\d{2})", text)  # digital signature stamp
    if m:
        return "%s-%s-%s" % m.groups(), "digital_signature"
    f = flat(text)
    m = re.search(r"Sincerely,?.{0,400}?\b(%s) (\d{1,2}), (\d{4})" % MONTHS, f)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(3)), MNUM[m.group(1)], int(m.group(2))), "signature_block"
    head = re.split(r"Dear |Re: GRAS Notice", f, maxsplit=1)[0][:800]
    m = re.search(r"\b(%s) (\d{1,2}), (\d{4})" % MONTHS, head)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(3)), MNUM[m.group(1)], int(m.group(2))), "letter_head"
    return None, None


def classify(text):
    f = flat(text).lower()
    for name, pat in RESPONSE_PATTERNS:
        if re.search(pat, f):
            return name
    return None


LIMIT_RE = re.compile(r"(?:at (?:a )?(?:maximum )?levels? (?:of )?(?:up to|not to exceed|of up to|ranging)[^.;(]{1,200}"
                      r"|up to [\d.,]+[^.;(]{0,160}"
                      r"|not intended for use in[^.]{1,300}"
                      r"|\((?:excluding|except)[^)]{1,300}\)"
                      r"|(?:excluding|except for|with the exception of) [^.;]{1,200})", re.I)


def parse_subject(text):
    f = flat(text)
    m = re.search(r"The subject of the notice is (.+?)(?:\. The notice informs| The notice informs|\. [A-Z][a-z]+ states that the notice)", f)
    if not m:
        m = re.search(r"The subject of the notice is (.{20,800}?\.)\s", f)
    if not m:
        m2 = re.search(r"(?:informs|notified) (?:FDA|us) (?:of|that) .{0,200}?view that (.{3,300}?) (?:is|are) GRAS,?(?: through| based on)[^,]{0,80},? (for use (?:as|in|at) .{5,600}?\.)\s", f)
        if not m2:
            return None, None, []
        use = m2.group(2).strip()
        return m2.group(1).strip(), use, [c.strip(" ,") for c in LIMIT_RE.findall(use)]
    para = m.group(1).strip()
    subj, use = para, None
    mm = re.search(r"\b(for use (?:as|in|at)\b.*)$", para)
    if mm:
        subj, use = para[: mm.start()].strip(" ,"), mm.group(1).strip()
    if use is None:
        m3 = re.search(r"(?:is|are) GRAS,?(?: through| based on)[^,]{0,80},? (for use (?:as|in|at) .{5,600}?\.)\s", f)
        if m3:
            use = m3.group(1).strip()
    conds = [c.strip(" ,") for c in LIMIT_RE.findall(para + " " + (use or ""))]
    # notifier statements of exclusions right after the subject sentence
    tail = f[m.end(): m.end() + 1200]
    for s in re.findall(r"[^.]*?(?:not intended for use|is not intended|are not intended)[^.]*\.", tail)[:2]:
        conds.append(s.strip())
    seen, out = set(), []
    for c in conds:
        if c.lower() not in seen:
            seen.add(c.lower()); out.append(c)
    return subj, use, out


def main(log=print, run_id=None, db_path=None):
    con = sqlite3.connect(db_path or C.DB_PATH)
    ledger.ensure_schema(con)
    old_letters = ledger.snapshot_letters(con)
    con.execute("DROP TABLE IF EXISTS letters")
    con.executescript(SCHEMA)
    idx = load_index()
    docs = con.execute("SELECT d.record_id, d.url, d.label, s.status FROM documents d LEFT JOIN substances s ON s.dataset=d.dataset AND s.record_id=d.record_id "
                       "WHERE d.dataset='GRASNotices' AND d.doc_type='fda_letter' AND d.source_type IN ('fda_pdf','fda_html')").fetchall()
    stats = {"letter_links": len(docs), "downloaded": 0, "extracted": 0, "needs_ocr": 0, "ocr_done": 0, "classified": 0, "dated": 0, "subject_parsed": 0}
    for grn, url, label, status in docs:
        r = idx.get(canon(url))
        if not r or r.get("status") != 200 or not r.get("file"):
            continue
        stats["downloaded"] += 1
        path = OUT / r["file"]
        if path.suffix == ".pdf":
            text, pages = pdf_text(path)
            fmt = "pdf"
        else:
            text, pages, fmt = html_text(path.read_bytes()), None, "html"
        needs_ocr = 0
        if fmt == "pdf" and len(text.strip()) < 150 * max(pages or 1, 1):
            o = ocr_pdf(path)
            if o and len(o.strip()) > len(text.strip()):
                text = o; stats["ocr_done"] += 1
            else:
                needs_ocr = 1; stats["needs_ocr"] += 1
        d, dsrc = parse_date(text)
        if not d:
            cd = con.execute("SELECT date_decision FROM substances WHERE dataset='GRASNotices' AND record_id=?", (grn,)).fetchone()
            if cd and cd[0]:
                d, dsrc = cd[0], "inventory_closure_date"
        resp = classify(text)
        subj, use, conds = parse_subject(text)
        corr = 1 if re.search(r"This letter corrects|revised letter|corrected letter", flat(text)[:1500], re.I) else 0
        stats["extracted"] += 1
        stats["classified"] += bool(resp); stats["dated"] += bool(d); stats["subject_parsed"] += bool(subj)
        con.execute("INSERT OR REPLACE INTO letters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (grn, canon(url), label, r["file"], fmt, d, dsrc, resp, status, subj, use, json.dumps(conds), corr,
                     pages, len(text), needs_ocr, text, r.get("fetched_at"), now()))
    ts = now()
    ev_count, _ = ledger.diff_letters(old_letters, con, run_id=run_id, detected_at=ts, log=log)
    stats["change_events"] = ev_count
    con.execute("INSERT OR REPLACE INTO build_info VALUES ('letters_extracted_at', ?)", (ts,))
    con.execute("INSERT OR REPLACE INTO build_info VALUES ('letters_stats', ?)", (json.dumps(stats),))
    con.commit(); con.close()
    log("letters: " + json.dumps(stats))
    return stats


if __name__ == "__main__":
    main()
