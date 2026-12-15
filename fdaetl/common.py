import re
from datetime import datetime

MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
CAS_RE = re.compile(r"(?<![\d-])(\d{2,7}-\d{2}-\d)(?![\d-])")


def snake(name, taken):
    s = name.lower().replace("&", " and ").replace("µ", "u")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_") or "col"
    if s[0].isdigit():
        s = "c_" + s
    base, n = s, 2
    while s in taken:
        s = "%s_%d" % (base, n); n += 1
    taken.add(s)
    return s


def iso_date(v):
    """'12/04/2026' | 'Dec 4, 2026' | '1973' -> ISO ('2026-12-04' | '1973'); None if empty/unparseable."""
    if not v:
        return None
    v = v.strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", v)
    if m:
        mo, d, y = map(int, m.groups())
        try:
            return datetime(y, mo, d).strftime("%Y-%m-%d")
        except ValueError:
            return None
    m = re.fullmatch(r"([A-Za-z]{3})[a-z]*\.? (\d{1,2}), (\d{4})", v)
    if m and m.group(1).lower() in MONTHS:
        return datetime(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))).strftime("%Y-%m-%d")
    if re.fullmatch(r"\d{4}", v):
        return v
    return None


def first_cas(*texts):
    for t in texts:
        if t:
            m = CAS_RE.search(t)
            if m:
                return m.group(1)
    return None


def cas_checksum_ok(cas):
    digits = cas.replace("-", "")
    body, chk = digits[:-1], int(digits[-1])
    return sum(int(d) * (i + 1) for i, d in enumerate(reversed(body))) % 10 == chk


def normalize_url(url):
    """Fix typos seen in FDA hrefs: stray spaces, '//' inside the path (e.g. /media/170674//download)."""
    u = (url or "").strip().replace(" ", "")
    m = re.match(r"^(https?://[^/]+)(/.*)$", u)
    if m:
        u = m.group(1) + re.sub(r"/{2,}", "/", m.group(2))
    return u


def source_type(url):
    u = (url or "").lower()
    if not u:
        return "none"
    if "wayback.archive-it.org" in u:
        return "archive_it"
    if "regulations.gov" in u:
        return "regulations_gov"
    if re.search(r"fda\.gov/media/+\d+/download", u):
        return "fda_pdf"  # also matches wcms-internet.fda.gov and the //-typo variant
    if "fda.gov/food/gras-notice-inventory/agency-response-letter" in u:
        return "fda_html"
    if "ntrl.ntis.gov" in u:
        return "ntis"
    if "fda.gov" in u:
        return "fda_html"
    return "other"
