"""Clean the FDA bulk 'xls' exports (really CSV, Windows-1252, with note rows, =T("x") wrapping, HTML entities)."""
import csv
import io
import re
from html import unescape

from .htmlparse import SUBS, SUPS, squash

T_WRAP = re.compile(r'^=T\("(.*)"\)$', re.S)
TAG = re.compile(r"<[^>]+>")
BR = re.compile(r"<\s*br\s*/?\s*>", re.I)
SUBSUP = re.compile(r"<(sub|sup)>(.*?)</\1>", re.I | re.S)
OK_SS = set("0123456789+-=()₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")
UNDEFINED_CP1252 = {0x81: "\u0081", 0x8D: "\u008d", 0x8F: "\u008f", 0x90: "\u0090", 0x9D: "\u009d"}


def decode_cp1252(b):
    """cp1252 decode; undecodable bytes become U+FFFD and are counted (reported in data quality)."""
    out = []
    try:
        return b.decode("cp1252"), 0
    except UnicodeDecodeError:
        s = b.decode("cp1252", errors="replace")
        return s, s.count("\ufffd")


def _subsup(m):
    tbl = SUBS if m.group(1).lower() == "sub" else SUPS
    out = m.group(2).translate(tbl)
    return out if out and all(ch in OK_SS for ch in out) else m.group(2)


def clean_value(v):
    """=T("1") -> 1; strip, <br> -> ' | ', sub/sup -> unicode, remove tags, unescape entities, remove diamonds, squash spaces."""
    if v is None:
        return None
    v = v.strip()
    m = T_WRAP.match(v)
    if m:
        v = m.group(1)
    v = unescape(v) if "&" in v and "<" not in v else v
    v = BR.sub("\n", v)
    v = SUBSUP.sub(_subsup, v)
    v = TAG.sub("", v)
    v = unescape(v)
    v = v.replace(chr(34) * 2, chr(34))  # some exports double-escape quotes inside quoted fields
    v = v.replace("\u2666", "\n").replace("♦", "\n")  # &diams; separates alternative names
    parts = [squash(p) for p in v.split("\n")]
    v = " | ".join(p for p in parts if p)
    return v or None


def parse_csv_bytes(b):
    """-> dict(meta, header, rows(list of list of clean str|None), stats)"""
    text, bad = decode_cp1252(b)
    text = text.lstrip("\ufeff")
    rdr = list(csv.reader(io.StringIO(text, newline="")))
    meta = {"downloaded_from": None, "last_updated": None, "download_date": None, "source_url": None, "notes": []}
    hdr_i = None
    for i, row in enumerate(rdr):
        if not any(c.strip() for c in row):
            continue
        first = row[0].strip()
        if first.startswith("Downloaded from"):
            meta["downloaded_from"] = first
            m = re.search(r"Downloaded from (.*?); (https?://\S+?); Last updated ([\d/]+); downloaded ([\d/]+)", first)
            if m:
                meta["title"], meta["source_url"], meta["last_updated"], meta["download_date"] = (unescape(m.group(1)).strip(), m.group(2), m.group(3), m.group(4))
            continue
        nonempty = sum(1 for c in row if c.strip())
        if len(row) >= 3 and nonempty >= 3 or (len(row) >= 2 and nonempty >= 2):
            hdr_i = i
            break
        meta["notes"].append(clean_value(first))
    if hdr_i is None:
        raise ValueError("no header row found")
    header = [squash(c) for c in rdr[hdr_i]]
    width = len(header)
    rows, ragged, blank = [], 0, 0
    for row in rdr[hdr_i + 1:]:
        if not any(c.strip() for c in row):
            blank += 1
            continue
        if len(row) != width:
            ragged += 1
            row = (row + [""] * width)[:width]
        rows.append([clean_value(c) for c in row])
    return {"meta": meta, "header": header, "rows": rows,
            "stats": {"undecodable_bytes": bad, "ragged_rows": ragged, "blank_rows": blank, "note_rows": len(meta["notes"])}}
