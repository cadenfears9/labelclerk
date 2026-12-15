"""Small stdlib HTML helpers for the FDCC listing and detail pages."""
import re
from html import unescape
from html.parser import HTMLParser

WS = re.compile(r"[\s\u00a0]+")


def squash(s):
    return WS.sub(" ", unescape(s or "")).strip()


class _TableParser(HTMLParser):
    """Collects <tr> rows of the table with the wanted id: each cell = {text, links}."""

    def __init__(self, table_id):
        super().__init__(convert_charrefs=True)
        self.table_id = table_id
        self.depth = 0          # table nesting depth once inside target table
        self.in_target = False
        self.rows = []          # list of {"cls":..., "cells":[{"tag","text","links"}]}
        self._row = None
        self._cell = None
        self._in_head = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            if self.in_target:
                self.depth += 1
            elif a.get("id") == self.table_id:
                self.in_target = True
                self.depth = 1
            return
        if not self.in_target:
            return
        if tag == "tr":
            self._row = {"cls": a.get("class", ""), "cells": [], "in_head": self._in_head}
        elif tag in ("td", "th") and self._row is not None:
            self._cell = {"tag": tag, "parts": [], "links": []}
        elif tag == "thead":
            self._in_head = True
        elif tag == "br" and self._cell is not None:
            self._cell["parts"].append("\n")
        elif tag == "a" and self._cell is not None and a.get("href"):
            self._cell["links"].append({"href": a["href"], "text": ""})
            self._cell["_open_a"] = True
        elif tag in ("sub", "sup") and self._cell is not None:
            self._cell["parts"].append("<%s>" % tag)

    def handle_endtag(self, tag):
        if not self.in_target:
            return
        if tag == "table":
            self.depth -= 1
            if self.depth == 0:
                self.in_target = False
            return
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._cell["text"] = "".join(self._cell.pop("parts"))
            self._cell.pop("_open_a", None)
            self._row["cells"].append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag == "thead":
            self._in_head = False
        elif tag == "a" and self._cell is not None:
            self._cell["_open_a"] = False
        elif tag in ("sub", "sup") and self._cell is not None:
            self._cell["parts"].append("</%s>" % tag)

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["parts"].append(data)
            if self._cell.get("_open_a") and self._cell["links"]:
                self._cell["links"][-1]["text"] += data


def parse_table(html_text, table_id):
    p = _TableParser(table_id)
    p.feed(html_text)
    return p.rows


SUBS = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")
SUPS = str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")


def cell_text(cell):
    """Plain text of a parsed cell: newlines kept for <br>, sub/sup converted when possible."""
    t = cell["text"] if isinstance(cell, dict) else cell
    def sub(m):
        inner = m.group(2)
        tbl = SUBS if m.group(1) == "sub" else SUPS
        out = inner.translate(tbl)
        return out if all(ch in "0123456789+-=()₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾" for ch in out) else inner
    t = re.sub(r"<(sub|sup)>(.*?)</\1>", sub, t, flags=re.S)
    lines = [squash(x) for x in t.split("\n")]
    return " | ".join(x for x in lines if x)


def listing_meta(html_text):
    m = re.search(r"Records Found:\s*([\d,]+)", html_text)
    count = int(m.group(1).replace(",", "")) if m else None
    m = re.search(r"Page Last Updated:\s*([\d/]+)", html_text)
    updated = m.group(1) if m else None
    m = re.search(r"<title>(.*?)</title>", html_text, re.S)
    title = squash(m.group(1)) if m else None
    return {"records_found": count, "page_last_updated": updated, "title": title}


def parse_listing(html_text):
    """-> (headers, rows). rows = list of list-of-cells (cell dicts) for body rows of #summaryTable."""
    rows = parse_table(html_text, "summaryTable")
    headers, body = None, []
    for r in rows:
        if not r["cells"]:
            continue
        if r["cells"][0]["tag"] == "th":
            if headers is None:
                headers = [squash(re.sub(r"<[^>]+>", "", c["text"])) for c in r["cells"]]
            continue
        body.append(r["cells"])
    return headers or [], body


def parse_detail(html_text):
    """Detail page -> {"title":..., "subtitle":..., "fields":{label:{"text","links"}}}."""
    m = re.search(r'<h1 class="h1">(.*?)</h1>', html_text, re.S)
    title = squash(re.sub(r"<[^>]+>", "", m.group(1))) if m else None
    m = re.search(r'<h2 class="h2">(.*?)</h2>', html_text, re.S)
    sub = squash(re.sub(r"<[^>]+>", "", m.group(1))) if m else None
    rows = parse_table(html_text, "detailTable")
    fields = {}
    order = []
    for r in rows:
        c = r["cells"]
        if len(c) >= 2 and c[0]["tag"] == "th":
            label = squash(c[0]["text"]).rstrip(":").strip()
            if not label and order:  # continuation row (e.g. the link line under "Additional correspondence")
                prev = fields[order[-1]]
                prev["text"] = (prev["text"] + " | " + cell_text(c[1])).strip(" |")
                prev["links"] = prev["links"] + c[1]["links"]
                continue
            key = label
            n = 2
            while key in fields:
                key = "%s #%d" % (label, n); n += 1
            fields[key] = {"text": cell_text(c[1]), "links": c[1]["links"]}
            order.append(key)
    m = re.search(r"Page Last Updated:\s*([\d/]+)", html_text)
    return {"title": title, "subtitle": sub, "fields": fields, "order": order,
            "page_last_updated": m.group(1) if m else None}
