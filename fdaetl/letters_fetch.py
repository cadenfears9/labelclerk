"""Day 2: polite, resumable downloader for FDA response letters on www.fda.gov.

- Targets: documents.doc_type='fda_letter' with source_type fda_pdf / fda_html (Archive-It links are never visited).
- Obeys robots.txt: checks can_fetch() per URL and waits max(30 s, Crawl-delay) between requests. One request at a time.
- Resumable: every response is cached in data/raw/letters/ and logged in data/raw/letters/index.jsonl; reruns skip done URLs.
Usage: python3 -m fdaetl.letters_fetch [--max N] [--retry-failed]
"""
import hashlib, json, os, sqlite3, sys, time, urllib.error, urllib.request, urllib.robotparser
from datetime import datetime, timezone
from . import config as C

OUT = C.RAW / "letters"
INDEX = OUT / "index.jsonl"
LOG = C.ROOT / "logs" / "letters_fetch.log"
UA = "fda-inventory-research/0.2 (unofficial, read-only research crawler; fetches FDA GRAS response letters one at a time, honors robots.txt Crawl-delay)"
MIN_DELAY = 30.0


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = "%s %s" % (now(), msg)
    with open(LOG, "a") as f:
        f.write(line + "\n")
    print(line, flush=True)


def canon(url):
    u = url.strip()
    if u.startswith("http://"):
        u = "https://" + u[7:]
    u = u.replace("://fda.gov", "://www.fda.gov").replace("://wcms-internet.fda.gov", "://www.fda.gov")
    return u


def key(url):
    return hashlib.sha1(url.encode()).hexdigest()[:20]


def targets():
    con = sqlite3.connect(C.DB_PATH)
    rows = con.execute("SELECT DISTINCT url FROM documents WHERE doc_type='fda_letter' AND source_type IN ('fda_pdf','fda_html') ORDER BY url").fetchall()
    con.close()
    seen, out = set(), []
    for (u,) in rows:
        c = canon(u)
        if c not in seen:
            seen.add(c); out.append(c)
    return out


def load_index():
    done = {}
    if INDEX.exists():
        for line in INDEX.open():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            done[r["url"]] = r  # last record wins
    return done


def main(argv):
    OUT.mkdir(parents=True, exist_ok=True)
    maxn = int(argv[argv.index("--max") + 1]) if "--max" in argv else None
    retry = "--retry-failed" in argv
    rp = urllib.robotparser.RobotFileParser("https://www.fda.gov/robots.txt")
    rp.read()
    delay = max(MIN_DELAY, float(rp.crawl_delay(UA) or 0), float(rp.crawl_delay("*") or 0))
    allt = targets()
    done = load_index()
    def finished(r):
        return r and (r.get("status") in (200, 404, 410) or (r.get("attempts", 0) >= 3 and not retry))
    todo = [u for u in allt if not finished(done.get(u))]
    log("start: %d targets, %d already done, %d to fetch, delay %.0fs, pid %d" % (len(allt), len(allt) - len(todo), len(todo), delay, os.getpid()))
    n = 0
    last = 0.0
    for u in todo:
        if maxn is not None and n >= maxn:
            break
        if not rp.can_fetch(UA, u):
            rec = {"url": u, "status": "robots_disallowed", "fetched_at": now(), "attempts": 3}
            with open(INDEX, "a") as f: f.write(json.dumps(rec) + "\n")
            log("skip (robots): " + u); continue
        wait = delay - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        prev = done.get(u) or {}
        rec = {"url": u, "attempts": prev.get("attempts", 0) + 1, "fetched_at": now()}
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.5"})
            with urllib.request.urlopen(req, timeout=120) as r:
                body = r.read()
                ctype = r.headers.get("Content-Type", "")
                rec.update(status=r.status, final_url=r.geturl(), content_type=ctype, bytes=len(body))
            ext = ".pdf" if (body[:5] == b"%PDF-" or "pdf" in ctype) else ".html"
            path = OUT / (key(u) + ext)
            path.write_bytes(body)
            rec["file"] = path.name
            rec["sha1"] = hashlib.sha1(body).hexdigest()
        except urllib.error.HTTPError as e:
            rec.update(status=e.code, error=str(e))
        except Exception as e:
            rec.update(status="error", error=repr(e)[:300])
        last = time.time()
        done[u] = rec
        with open(INDEX, "a") as f:
            f.write(json.dumps(rec) + "\n")
        n += 1
        ok = sum(1 for x in done.values() if x.get("status") == 200)
        log("[%d/%d] %s %s %s bytes | ok total %d/%d" % (n, len(todo), rec.get("status"), u, rec.get("bytes", "-"), ok, len(allt)))
    ok = sum(1 for x in load_index().values() if x.get("status") == 200)
    log("finished: ok %d of %d targets" % (ok, len(allt)))


if __name__ == "__main__":
    main(sys.argv[1:])
