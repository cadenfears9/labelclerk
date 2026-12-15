"""One stdlib HTTP process: static site (site/public) + REST API (/v1) + MCP Streamable HTTP (/mcp) + waitlist stub.
Run: python3 serve.py --host 127.0.0.1 --port 8787
"""
import csv, io, json, re, sqlite3, uuid, os
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from . import store, keys, mcp, brand, billing

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = ROOT / "site" / "public"
WAITLIST_DB = Path(os.environ.get("WAITLIST_DB") or ROOT / "data" / "waitlist.db")
ALLOWED_ORIGINS = set(filter(None, os.environ.get("ALLOWED_ORIGINS", "").split(","))) | {"http://127.0.0.1:8787", "http://localhost:8787"}
CT = {".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript", ".json": "application/json", ".xml": "application/xml",
      ".txt": "text/plain; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2", ".ico": "image/x-icon"}

P = lambda name, desc, typ="string", **kw: dict({"name": name, "in": "query", "required": False, "description": desc, "schema": {"type": typ}}, **kw)


def openapi():
    meta = {"type": "object", "description": "disclaimer, source, data_built_at"}
    def resp(desc):
        return {"200": {"description": desc, "content": {"application/json": {"schema": {"type": "object", "properties": {"meta": meta}}}}},
                "400": {"description": "Bad parameter"}, "401": {"description": "Unknown API key"}, "429": {"description": "Rate limit or quota reached"}}
    return {"openapi": "3.1.0",
            "info": {"title": brand.NAME + " API: FDA food ingredient & packaging inventories (unofficial)", "version": "0.3.0", "description": store.DISCLAIMER +
                     " Read-only. Send your key as 'Authorization: Bearer <key>' or 'X-API-Key'. Without a key: 30 calls/day per IP."},
            "servers": [{"url": "/"}],
            "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}, "apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}},
            "security": [{}, {"bearer": []}, {"apiKey": []}],
            "paths": {
                "/v1/substances": {"get": {"summary": "Search all 18 inventories", "operationId": "searchSubstances", "parameters": [
                    P("q", "Free text: name, synonym, notifier, exact CAS or record id"), P("name", "Name or synonym substring"), P("cas", "Exact CAS number"),
                    P("grn", "GRAS notice number"), P("dataset", "Dataset name(s), comma-separated"), P("notifier", "Notifier substring"),
                    P("status", "FDA status/response substring"), P("date_from", "YYYY[-MM[-DD]]"), P("date_to", "YYYY[-MM[-DD]]"),
                    P("date_field", "decision|received"), P("sort", "relevance|date_desc|date_asc|name"), P("limit", "1-100", "integer"), P("offset", ">=0", "integer")],
                    "responses": resp("total, results[]")}},
                "/v1/records/{dataset}/{record_id}": {"get": {"summary": "One record with original FDA fields, documents and letters", "operationId": "getRecord",
                    "parameters": [{"name": "dataset", "in": "path", "required": True, "schema": {"type": "string"}}, {"name": "record_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": resp("record, original_fields, documents[], letters[]")}},
                "/v1/records/{dataset}/{record_id}/documents": {"get": {"summary": "Document links for a record", "operationId": "getDocuments",
                    "parameters": [{"name": "dataset", "in": "path", "required": True, "schema": {"type": "string"}}, {"name": "record_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": resp("documents[]")}},
                "/v1/gras/{grn}": {"get": {"summary": "GRAS notice with parsed FDA letter fields", "operationId": "getGrasNotice",
                    "parameters": [{"name": "grn", "in": "path", "required": True, "schema": {"type": "string"}}, P("include_letter_text", "true to include letter text", "boolean")],
                    "responses": resp("GRAS notice")}},
                "/v1/gras/{grn}/letters": {"get": {"summary": "FDA response letters for a GRAS notice, with text", "operationId": "getGrasLetters",
                    "parameters": [{"name": "grn", "in": "path", "required": True, "schema": {"type": "string"}}], "responses": resp("letters[]")}},
                "/v1/datasets": {"get": {"summary": "The 18 inventories with 'as of' dates", "operationId": "listDatasets", "responses": resp("datasets[]")}},
                "/v1/changes": {"get": {"summary": "Recent changes between refreshes", "operationId": "recentChanges",
                    "parameters": [P("since", "ISO timestamp"), P("dataset", "dataset"), P("limit", "1-500", "integer")], "responses": resp("changes[], latest_gras_decisions[]")}},
                "/v1/export/{dataset}.csv": {"get": {"summary": "Bulk CSV export (planned paid tier only)", "operationId": "exportDataset",
                    "parameters": [{"name": "dataset", "in": "path", "required": True, "schema": {"type": "string"}}], "responses": {"200": {"description": "CSV"}, "403": {"description": "Tier does not include export"}}}},
                "/mcp": {"post": {"summary": "MCP Streamable HTTP endpoint (JSON-RPC 2.0)", "operationId": "mcp", "responses": {"200": {"description": "JSON-RPC response"}}}},
            }}


def docs_html():
    rows = "".join("<tr><td><code>GET %s</code></td><td>%s</td></tr>" % (p, v.get("get", v.get("post"))["summary"]) for p, v in openapi()["paths"].items())
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>API reference</title>"
            "<style>body{font:16px/1.5 system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;color:#1d2a26}code{background:#eef2ef;padding:.1em .3em}td{padding:.4rem;border-bottom:1px solid #d9e0dc;vertical-align:top}</style>"
            "<h1>API reference</h1><p><strong>%s</strong></p><p>Machine-readable spec: <a href='/openapi.json'>/openapi.json</a>. MCP endpoint: <code>POST /mcp</code>.</p><table>%s</table>" % (store.DISCLAIMER, rows))


def waitlist_add(email, role, use_case, would_pay):
    WAITLIST_DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(WAITLIST_DB)
    c.execute("CREATE TABLE IF NOT EXISTS waitlist (email TEXT PRIMARY KEY, role TEXT, use_case TEXT, would_pay TEXT, created_at TEXT)")
    c.execute("INSERT OR IGNORE INTO waitlist VALUES (?,?,?,?,?)", (email, role, use_case, would_pay, datetime.now(timezone.utc).isoformat()))
    c.commit(); c.close()


class H(BaseHTTPRequestHandler):
    server_version = "fdi/0.3"
    sys_version = ""

    def log_message(self, fmt, *a):
        if os.environ.get("QUIET") != "1":
            super().log_message(fmt, *a)

    def _send(self, code, body, ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, indent=1)
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def _ip(self):
        """Client address for keyless rate limits. Behind Fly's proxy the socket peer is the proxy, so every anonymous caller would share one counter;
        Fly sets Fly-Client-IP. Trusted only when running on Fly (FLY_APP_NAME is set there) or TRUST_FLY_CLIENT_IP=1; otherwise the header is spoofable."""
        if os.environ.get("FLY_APP_NAME") or os.environ.get("TRUST_FLY_CLIENT_IP") == "1":
            v = (self.headers.get("Fly-Client-IP") or "").strip()
            if v and len(v) <= 64:
                return v
        return self.client_address[0]

    def _key(self):
        a = self.headers.get("Authorization", "")
        if a.lower().startswith("bearer "):
            return a[7:].strip()
        return self.headers.get("X-API-Key") or None

    def _limit(self, cost=1):
        ok, info = keys.check(self._key(), self._ip(), cost)
        hdr = {}
        if "limit" in info:
            hdr = {"X-RateLimit-Limit": info["limit"], "X-RateLimit-Remaining": info.get("remaining", 0), "X-RateLimit-Reset": info.get("reset", "")}
        if not ok:
            if "retry_after" in info:
                hdr["Retry-After"] = info["retry_after"]
            self._send(info["status"], {"error": info["error"], "meta": store.meta()}, headers=hdr)
            return None
        return info, hdr

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path); path = u.path; qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        if path == "/healthz":
            return self._send(200, {"ok": True, "meta": store.meta()})
        if path == "/openapi.json":
            return self._send(200, openapi())
        if path in ("/docs", "/docs/") and not (PUBLIC / "docs" / "index.html").exists():
            return self._send(200, docs_html(), "text/html; charset=utf-8")
        if path == "/mcp":
            return self._send(405, {"error": "This server does not offer a server-to-client SSE stream; POST JSON-RPC to /mcp."}, headers={"Allow": "POST"})
        if path.startswith("/v1/"):
            return self.api(path, qs)
        if path.rstrip("/") == "/billing/success" and billing.enabled():
            return self.billing_success(qs.get("session_id", ""))
        return self.static(path)

    def billing_success(self, session_id):
        import html
        key = billing.take_reveal(session_id) if re.fullmatch(r"cs_[A-Za-z0-9_]{10,200}", session_id) else None
        if key:
            msg = ("<h1>You are subscribed</h1><p>Your API key is shown once. Copy it now and keep it private:</p><p><code id=key>%s</code></p>"
                   "<p>Send it as <code>Authorization: Bearer YOUR_KEY</code> or <code>X-API-Key</code>. Manage or cancel your plan any time from the link on the pricing page. "
                   "Lost it? Email hello@labelclerk.com and I will issue a new one.</p>" % html.escape(key))
        else:
            msg = ("<h1>Thanks</h1><p>If you just paid, your key can take up to a minute to appear: refresh this page. If you already had a key, it is active again on your new plan. "
                   "A key is only shown once. Questions: hello@labelclerk.com.</p>")
        page = ("<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><meta name=robots content=noindex>"
                "<title>Subscription</title><main style='font:16px/1.5 system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem'>%s</main></html>" % msg)
        return self._send(200, page, "text/html; charset=utf-8", {"Cache-Control": "no-store"})

    def api(self, path, qs):
        lim = self._limit()
        if not lim:
            return
        info, hdr = lim
        try:
            m = re.fullmatch(r"/v1/records/([^/]+)/([^/]+)(/documents)?", path)
            if path == "/v1/substances":
                data = store.search(q=qs.get("q"), name=qs.get("name"), cas=qs.get("cas"), grn=qs.get("grn"), dataset=qs.get("dataset"), notifier=qs.get("notifier"),
                                    status=qs.get("status"), date_from=qs.get("date_from"), date_to=qs.get("date_to"), date_field=qs.get("date_field", "decision"),
                                    sort=qs.get("sort", "relevance"), limit=qs.get("limit", 20), offset=qs.get("offset", 0))
            elif m and m.group(3):
                data = {"documents": store.documents(m.group(1), m.group(2))}
            elif m:
                data = store.record(m.group(1), m.group(2))
            elif re.fullmatch(r"/v1/gras/[^/]+/letters", path):
                g = path.split("/")[3]
                data = {"grn": store.norm_grn(g), "letters": store.letters(store.norm_grn(g) or "", include_text=True, max_chars=200000)}
            elif re.fullmatch(r"/v1/gras/[^/]+", path):
                data = store.gras_notice(path.split("/")[3], include_letter_text=qs.get("include_letter_text") in ("1", "true"))
            elif path == "/v1/datasets":
                data = {"datasets": store.datasets()}
            elif path == "/v1/changes":
                data = store.recent_changes(since=qs.get("since"), dataset=qs.get("dataset"), limit=qs.get("limit", 50))
            elif re.fullmatch(r"/v1/export/[^/]+\.csv", path):
                if info["tier"] != "bulk":
                    return self._send(403, {"error": "Bulk export is part of a planned paid tier.", "meta": store.meta()}, headers=hdr)
                ds = path.split("/")[3][:-4]
                rows = store.export_rows(ds)
                buf = io.StringIO(); buf.write("# " + store.DISCLAIMER + "\n")
                w = csv.DictWriter(buf, fieldnames=store.SUB_COLS); w.writeheader(); w.writerows(rows)
                return self._send(200, buf.getvalue(), "text/csv; charset=utf-8", hdr)
            else:
                return self._send(404, {"error": "No such endpoint. See /docs.", "meta": store.meta()}, headers=hdr)
        except ValueError as e:
            return self._send(400, {"error": str(e), "meta": store.meta()}, headers=hdr)
        if data is None:
            return self._send(404, {"error": "Not found.", "meta": store.meta()}, headers=hdr)
        data = dict(data); data["meta"] = store.meta()
        return self._send(200, data, headers=hdr)

    def static(self, path):
        rel = path.lstrip("/")
        f = (PUBLIC / rel).resolve()
        if f.is_dir():
            f = f / "index.html"
        if not str(f).startswith(str(PUBLIC.resolve())) or not f.is_file():
            nf = PUBLIC / "404.html"
            return self._send(404, nf.read_bytes() if nf.exists() else b"Not found", "text/html; charset=utf-8")
        return self._send(200, f.read_bytes(), CT.get(f.suffix, "application/octet-stream"), {"Cache-Control": "public, max-age=300"})

    def _body(self, maxlen=1_000_000):
        n = int(self.headers.get("Content-Length") or 0)
        if n > maxlen:
            raise ValueError("body too large")
        return self.rfile.read(n)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/mcp":
            return self.mcp_post()
        if path.startswith(("/api/stripe/", "/api/billing/")):
            return self.billing_post(path)
        if path == "/api/waitlist":
            try:
                raw = self._body(20000)
                if "json" in (self.headers.get("Content-Type") or ""):
                    d = json.loads(raw or b"{}")
                else:
                    d = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            except ValueError:
                return self._send(400, {"ok": False, "error": "Could not read the form."})
            email = (d.get("email") or "").strip().lower()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", email) or len(email) > 200:
                return self._send(400, {"ok": False, "error": "That email address doesn't look right. Check it and try again."})
            if d.get("website"):  # honeypot
                return self._send(200, {"ok": True})
            waitlist_add(email, (d.get("role") or "")[:100], (d.get("use_case") or "")[:1000], (d.get("would_pay") or "")[:50])
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "Not found"})

    def billing_post(self, path):
        if not billing.enabled():
            return self._send(404, {"error": "Not found"})
        try:
            raw = self._body(200000)
        except ValueError:
            return self._send(400, {"error": "body too large"})
        if path == "/api/stripe/webhook":
            # signature is checked on the RAW bytes, before anything is parsed
            if not billing.verify_signature(raw, self.headers.get("Stripe-Signature", ""), os.environ.get("STRIPE_WEBHOOK_SECRET", "")):
                return self._send(400, {"error": "bad signature"})
            try:
                res = billing.handle_event(json.loads(raw))
            except Exception as e:      # 500 makes Stripe retry for up to three days; the event id is only recorded on success
                print("stripe webhook error:", repr(e)[:300], flush=True)
                return self._send(500, {"error": "processing failed"})
            return self._send(200, {"ok": True, "result": res})
        if path == "/api/billing/checkout":
            try:
                if "json" in (self.headers.get("Content-Type") or ""):
                    d = json.loads(raw or b"{}")
                else:
                    d = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                url = billing.create_checkout(d.get("plan", ""), d.get("interval", "month"), (d.get("email") or "").strip()[:200] or None)
            except (ValueError, RuntimeError) as e:
                return self._send(400, {"error": str(e)[:200]})
            if "json" in (self.headers.get("Content-Type") or ""):
                return self._send(200, {"url": url})
            return self._send(303, b"", "text/plain", {"Location": url})
        if path == "/api/billing/portal":
            k = self._key()
            if not k or not keys.lookup(k):
                return self._send(401, {"error": "Send your API key to open your billing portal."})
            try:
                return self._send(200, {"url": billing.create_portal(k)})
            except LookupError as e:
                return self._send(404, {"error": str(e)})
            except RuntimeError as e:
                return self._send(502, {"error": "Billing is unavailable right now."})
        return self._send(404, {"error": "Not found"})

    def do_DELETE(self):
        if urlparse(self.path).path == "/mcp":
            return self._send(405, {"error": "Sessions are stateless here."}, headers={"Allow": "POST"})
        return self._send(404, {"error": "Not found"})

    def mcp_post(self):
        origin = self.headers.get("Origin")
        if origin and origin not in ALLOWED_ORIGINS:
            return self._send(403, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Origin not allowed"}})
        try:
            payload = json.loads(self._body() or b"null")
        except ValueError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        msgs = payload if isinstance(payload, list) else [payload]
        calls = sum(1 for m in msgs if isinstance(m, dict) and m.get("method") == "tools/call")
        hdr = {}
        if calls:
            lim = self._limit(calls)
            if not lim:
                return
            hdr = lim[1]
        resp = mcp.handle_payload(payload)
        if any(isinstance(m, dict) and m.get("method") == "initialize" for m in msgs):
            hdr["Mcp-Session-Id"] = uuid.uuid4().hex
        if resp is None:
            return self._send(202, b"", "application/json", hdr)
        return self._send(200, resp, "application/json", hdr)


def run(host="127.0.0.1", port=8787):
    srv = ThreadingHTTPServer((host, port), H)
    print("serving on http://%s:%d  (site /, API /v1, docs /docs, MCP /mcp)" % (host, port), flush=True)
    srv.serve_forever()
