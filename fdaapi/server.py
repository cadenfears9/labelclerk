"""One stdlib HTTP process: static site (site/public) + REST API (/v1) + MCP Streamable HTTP (/mcp) + waitlist stub.
Run: python3 serve.py --host 127.0.0.1 --port 8787
"""
import csv, io, json, re, sqlite3, uuid, os
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from . import store, keys, mcp, brand, billing, webhooks, alerts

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
                     " Read-only. Send your key as 'Authorization: Bearer <key>' or 'X-API-Key'. Without a key: 30 calls/day per IP. Free key: 1,000 calls/month, 30/minute (get one at /#free-key). "
                     "Pro: 10,000 calls/month, 120/minute, FDA change webhooks (up to 5), daily/weekly email alerts (up to 5). Team: 50,000 calls/month, 300/minute, FDA change webhooks (up to 20), email alerts (up to 20), CSV export. Paid plans: labelclerk.com/billing/plans/. At the limit the API returns 429."},
            "servers": [{"url": "/"}],
            "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}, "apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}},
            "security": [{}, {"bearer": []}, {"apiKey": []}],
            "paths": {
                "/v1/substances": {"get": {"summary": "Search all 18 inventories", "operationId": "searchSubstances", "parameters": [
                    P("q", "Free text: name, synonym, notifier, exact CAS or record id"), P("name", "Name or synonym substring"), P("cas", "Exact CAS number"),
                    P("grn", "GRAS notice number"), P("dataset", "Dataset name(s), comma-separated"), P("notifier", "Notifier substring"),
                    P("status", "FDA status/response substring"), P("date_from", "YYYY[-MM[-DD]]"), P("date_to", "YYYY[-MM[-DD]]"),
                    P("date_field", "decision|received"), P("sort", "relevance|date_desc|date_asc|name"), P("limit", "1-100", "integer"), P("offset", ">=0", "integer"),
                    P("include_ndi", "1 or true to add a separate ndi_notifications block of FDA NDIN list matches (dietary supplements only; off by default)")],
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
                "/v1/datasets": {"get": {"summary": "The 18 inventories with 'as of' dates, plus related_datasets[] (FDA NDIN list, dietary supplements) when loaded", "operationId": "listDatasets", "responses": resp("datasets[], related_datasets[]")}},
                "/v1/ndi": {"get": {"summary": "Search FDA's New Dietary Ingredient Notification (NDIN) list (dietary supplements only), with FDA's regulations.gov links and dated caveats", "operationId": "searchNdiNotifications",
                    "parameters": [
                        P("q", "Free text over ingredient name, firm or report number; or an NDIN number such as 1444 or 'NDIN 1444'"),
                        P("ingredient", "Ingredient name substring"), P("name", "Alias of ingredient"),
                        P("firm", "Firm (submitter) substring"), P("ndin", "NDIN number"),
                        P("submitted_from", "YYYY[-MM[-DD]]"), P("submitted_to", "YYYY[-MM[-DD]]"),
                        P("response_from", "YYYY[-MM[-DD]]"), P("response_to", "YYYY[-MM[-DD]]"),
                        P("sort", "ndin_asc (default)|ndin_desc|response_desc|response_asc|submission_desc|submission_asc|name"),
                        P("limit", "1-500", "integer"), P("offset", ">=0", "integer")],
                    "responses": resp("total, content_current_as_of, caveats[], results[]")}},
                "/v1/ndi/{ndin}": {"get": {"summary": "One NDIN from FDA's NDIN list, with FDA's own regulations.gov link, data-quality notes and dated caveats", "operationId": "getNdiNotification",
                    "parameters": [{"name": "ndin", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": dict(resp("result"), **{"404": {"description": "NDIN not on FDA's list"}})}},
                "/v1/changes": {"get": {"summary": "Recent changes between refreshes (pass detail=fields for field-level diffs with source links)", "operationId": "recentChanges",
                    "parameters": [
                        P("since", "ISO date or timestamp (UTC)"),
                        P("dataset", "Dataset name"),
                        P("detail", "summary (default) or fields (append-only change_events ledger with field, old_val, new_val, source_url, as_of_date)"),
                        P("cas", "Exact CAS number"),
                        P("grn", "GRAS notice number"),
                        P("entity_type", "substance|letter|document|dataset|state_law|ndi_notification"),
                        P("change", "added|changed|removed"),
                        P("limit", "1-500", "integer"),
                        P("offset", ">=0", "integer"),
                    ], "responses": resp("changes[], latest_gras_decisions[]")}},
                "/v1/export/{dataset}.csv": {"get": {"summary": "Bulk CSV export (Team plan only); use NDINotifications for the FDA NDIN list", "operationId": "exportDataset",
                    "parameters": [{"name": "dataset", "in": "path", "required": True, "schema": {"type": "string"}}], "responses": {"200": {"description": "CSV"}, "403": {"description": "Tier does not include export"}}}},
                "/v1/webhooks": {
                    "get": {"summary": "List your FDA change webhooks (Pro & Team plans)", "operationId": "listWebhooks",
                        "responses": {"200": {"description": "webhooks[], limit"}, "401": {"description": "Unknown API key"}, "403": {"description": "Paid plan required"}}},
                    "post": {"summary": "Create an HTTPS FDA change webhook with optional datasets, cas, or grn filters (Pro: up to 5, Team: up to 20). Signing secret is shown once.", "operationId": "createWebhook",
                        "responses": {"201": {"description": "webhook (with one-time secret)"}, "400": {"description": "Invalid URL or filter"}, "401": {"description": "Unknown API key"}, "403": {"description": "Paid plan required or quota reached"}}},
                },
                "/v1/webhooks/{id}": {
                    "delete": {"summary": "Delete one of your webhooks (Pro & Team plans)", "operationId": "deleteWebhook",
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                        "responses": {"200": {"description": "deleted"}, "401": {"description": "Unknown API key"}, "403": {"description": "Paid plan required"}, "404": {"description": "Webhook not found"}}},
                },
                "/v1/webhooks/{id}/test": {
                    "post": {"summary": "Send a signed test ping payload to one of your webhooks (Pro & Team plans)", "operationId": "testWebhook",
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                        "responses": {"200": {"description": "delivered, status_code, error, delivery_id"}, "401": {"description": "Unknown API key"}, "403": {"description": "Paid plan required"}, "404": {"description": "Webhook not found"}}},
                },
                "/v1/substances/{id}": {"get": {"summary": "Lookup a substance by Dataset:record_id, CAS number, or record_id, including linked US state food-additive rules", "operationId": "getSubstanceById",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": resp("record, state_rules[]")}},
                "/v1/state-laws": {"get": {"summary": "US state food-additive laws and statutory status records with primary .gov source links and status_as_of date", "operationId": "listStateLaws",
                    "parameters": [
                        P("state", "State name or 2-letter code, e.g. CA or California"),
                        P("jurisdiction", "Alias of state"),
                        P("cas", "Exact CAS number, e.g. 16423-68-0"),
                        P("q", "Free text over substance name, bill citation, title or summary"),
                        P("effective_before", "YYYY[-MM[-DD]]"),
                        P("effective_after", "YYYY[-MM[-DD]]"),
                        P("limit", "1-500", "integer"),
                        P("offset", ">=0", "integer"),
                    ], "responses": resp("total, status_as_of, disclaimer, results[]")}},
                "/v1/catalysts": {"get": {"summary": "Upcoming and recent federal FDA and US state food-additive regulatory catalyst dates with primary .gov citations", "operationId": "listCatalysts",
                    "parameters": [
                        P("jurisdiction", "Jurisdiction substring, e.g. California or Federal"),
                        P("cas", "Exact CAS number, e.g. 16423-68-0"),
                        P("date_from", "YYYY[-MM[-DD]]"),
                        P("date_to", "YYYY[-MM[-DD]]"),
                        P("limit", "1-200", "integer"),
                    ], "responses": resp("total, status_as_of, disclaimer, results[]")}},
                "/v1/alerts": {
                    "get": {"summary": "List your daily/weekly email change alert subscriptions and recent delivery logs (Pro & Team plans)", "operationId": "listAlerts",
                        "responses": {"200": {"description": "alerts[], limit"}, "401": {"description": "Unknown API key"}, "403": {"description": "Paid plan required"}}},
                    "post": {"summary": "Create a daily or weekly email change alert subscription with optional datasets, cas_numbers, grn_numbers, states, and include_catalysts filters (Pro: up to 5, Team: up to 20)", "operationId": "createAlert",
                        "responses": {"201": {"description": "alert"}, "400": {"description": "Invalid email, cadence, or filter"}, "401": {"description": "Unknown API key"}, "403": {"description": "Paid plan required or quota reached"}}},
                },
                "/v1/alerts/{id}": {
                    "delete": {"summary": "Delete one of your email alert subscriptions (Pro & Team plans)", "operationId": "deleteAlert",
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                        "responses": {"200": {"description": "deleted"}, "401": {"description": "Unknown API key"}, "403": {"description": "Paid plan required"}, "404": {"description": "Alert subscription not found"}}},
                },
                "/v1/alerts/{id}/test": {
                    "post": {"summary": "Render a sample cited digest and send via configured transport or dry-run preview (Pro & Team plans)", "operationId": "testAlert",
                        "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                        "responses": {"200": {"description": "status, transport, item_count, subject, preview_text"}, "401": {"description": "Unknown API key"}, "403": {"description": "Paid plan required"}, "404": {"description": "Alert subscription not found"}}},
                },
                "/mcp": {"post": {"summary": "MCP Streamable HTTP endpoint (JSON-RPC 2.0). Each tools/call counts as one call against your key.", "operationId": "mcp", "responses": {"200": {"description": "JSON-RPC response"}}}},
                "/api/keys/free": {"post": {"summary": "Get a free API key (1,000 calls/month). Body: email, agree=true. One active free key per email; 3 keys per IP per day. The key is shown once.", "operationId": "freeKey",
                    "responses": {"200": {"description": "key (shown once)"}, "400": {"description": "Bad email or terms not accepted"}, "409": {"description": "This email already has a free key"}, "429": {"description": "Too many signups from this address today"}}}},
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


def limit_help(tier):
    """Extra fields on HTTP 429 responses: where to get a free key and where paid plans are."""
    base = _site_url()
    links = {"plans": base + "/billing/plans/"}
    if tier == "anon":
        links = {"free_key": base + "/#free-key", **links}
        msg = ("No-key calls are limited to 30 a day and 10 a minute per IP address. Get a free key for 1,000 calls a month at %s, "
               "or see Pro ($29/month) and Team ($79/month, CSV export) at %s." % (links["free_key"], links["plans"]))
    elif tier == "free":
        msg = "Need more calls or commercial use? Pro ($29/month, 10,000 calls) and Team ($79/month, 50,000 calls, CSV export): %s." % links["plans"]
    elif tier == "pro":
        msg = "Need more calls or CSV export? Team ($79/month, 50,000 calls, CSV export): %s." % links["plans"]
    else:
        msg = "Plans and billing: %s. For higher volume, email %s." % (links["plans"], brand.FEEDBACK_CONTACT)
    return {"help": msg, "links": links}


def _site_url():
    try:
        return (json.loads((ROOT / "brand.json").read_text()).get("site_url") or "https://labelclerk.com").rstrip("/")
    except (OSError, ValueError):
        return "https://labelclerk.com"


_BS = None


def _build_site():
    """Load site/build_site.py once so /search/ uses the same header, footer and page shell as the static pages."""
    global _BS
    if _BS is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("lc_build_site", ROOT / "site" / "build_site.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.BUILT = store.build_info().get("built_at", "")
        _BS = mod
    return _BS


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
            body = {"error": info["error"], "meta": store.meta()}
            if info["status"] == 429:   # point callers at the free key and paid plans (REST and MCP share this path)
                body.update(limit_help(info.get("tier")))
            self._send(info["status"], body, headers=hdr)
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
            # Browsers (Accept includes text/html) get a human-readable page. MCP clients asking for text/event-stream keep the old 405.
            accept = (self.headers.get("Accept") or "").lower()
            if "text/html" in accept and "text/event-stream" not in accept:
                return self.mcp_info_page()
            return self._send(405, {"error": "This server does not offer a server-to-client SSE stream; POST JSON-RPC to /mcp."}, headers={"Allow": "POST"})
        if path.startswith("/v1/"):
            return self.api(path, qs)
        if path.rstrip("/") == "/billing/success" and billing.enabled():
            return self.billing_success(qs.get("session_id", ""))
        if path.rstrip("/") in ("/billing/plans", "/billing/manage") and billing.enabled():
            return self.billing_page(path.rstrip("/").rsplit("/", 1)[1])
        if path.rstrip("/") == "/search":
            return self.search_page(qs)
        if path.rstrip("/") == "/alerts/unsubscribe":
            return self.alerts_unsubscribe(qs, confirm=False)
        return self.static(path)

    def alerts_unsubscribe(self, qs, confirm):
        """Unsubscribe link carried in every digest email (/alerts/unsubscribe/?token=...).
        GET only shows a confirm button, so mail scanners that prefetch links cannot unsubscribe anyone by accident.
        POST turns the one alert off (also what RFC 8058 one-click sends). No API key needed; the random token is the only credential."""
        import html as _h
        token = (qs.get("token") or "").strip()
        nostore = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}
        valid = bool(re.fullmatch(r"[A-Za-z0-9_-]{16,64}", token))
        if confirm and valid:
            res = alerts.unsubscribe(token)
        else:
            res = "confirm" if valid else None
        if res is None:
            code, body = 404, "<h1>Unsubscribe link not recognized</h1><p>This link is incomplete or no longer valid. Email <a href='mailto:hello@labelclerk.com'>hello@labelclerk.com</a> and I will remove the alert for you.</p>"
        elif res == "confirm":
            code, body = 200, ("<h1>Unsubscribe from this alert</h1><p>Stop sending this Label Clerk change-alert digest?</p>"
                               "<form method=post action='/alerts/unsubscribe/'><input type=hidden name=token value='%s'><button type=submit>Unsubscribe</button></form>" % _h.escape(token))
        elif res == "already_off":
            code, body = 200, "<h1>Already unsubscribed</h1><p>This alert is already turned off. No more digests will be sent for it.</p>"
        else:
            code, body = 200, "<h1>Unsubscribed</h1><p>This alert is turned off. No more digests will be sent for it.</p>"
        page = ("<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><meta name=robots content=noindex>"
                "<title>Unsubscribe | Label Clerk</title><main style='font:16px/1.5 system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem'>%s"
                "<p><a href='/alerts/'>Back to alerts</a></p></main></html>" % body)
        return self._send(code, page, "text/html; charset=utf-8", nostore)

    def search_page(self, qs):
        """Server-rendered site search (/search/?q=...), including a no-JavaScript empty page. Reads SQLite directly; not counted as an API call."""
        from . import sitesearch
        bs = _build_site()
        shell = lambda t, d, b, pth: bs.page(t, d, b, pth).replace('<meta name="description"', '<meta name="robots" content="noindex,follow"><meta name="description"', 1)
        try:
            html_out = sitesearch.results_page(shell, qs)
        except ValueError as e:
            import html as _h
            html_out = shell("Search | " + brand.NAME, "Search", '<div class="wrap page"><h1>Search</h1><p>%s</p><p><a href="/search/">Back to search</a></p></div>' % _h.escape(str(e)), "/search/")
        return self._send(200, html_out, "text/html; charset=utf-8", {"Cache-Control": "no-store"})

    GLAMA_CONNECTOR = "https://glama.ai/mcp/connectors/io.github.cadenfears9/labelclerk"
    MCP_CONFIG = ('{\n  "mcpServers": {\n    "%s": {\n      "url": "%s/mcp",\n'
                  '      "headers": { "Authorization": "Bearer YOUR_KEY" }\n    }\n  }\n}')

    def _shell(self, title, desc, body, path, noindex=False):
        """Wrap server-rendered content in the same header, nav, disclaimer and footer as the static site."""
        out = _build_site().page(title, desc, body, path)
        if noindex:
            out = out.replace('<meta name="description"', '<meta name="robots" content="noindex"><meta name="description"', 1)
        return out

    def mcp_info_page(self):
        import html
        cfg = html.escape(self.MCP_CONFIG % (brand.SLUG, _site_url()))
        tools = [("search_substances", "Search all 18 inventories by name, CAS number, GRAS notice number, notifier, FDA status or date."),
                 ("get_record", "Full detail of one record, including the original FDA fields, linked documents and letters."),
                 ("get_gras_notice", "One GRAS notice with parsed FDA response-letter fields, and optionally the letter text."),
                 ("list_datasets", "The 18 inventories, with record counts and FDA 'page last updated' dates."),
                 ("recent_changes", "Records added, changed or removed between monthly data refreshes.")]
        rows = "".join('<tr><th scope="row"><code>%s</code></th><td>%s</td></tr>'  % (html.escape(n), html.escape(d)) for n, d in tools)
        body = f"""<div class="wrap"><div class="page"><h1>Label Clerk MCP server</h1>
<p class="lede">This address is the hosted MCP (Model Context Protocol) endpoint for {html.escape(brand.NAME)}. MCP clients connect to it over Streamable HTTP by sending JSON-RPC requests with <code>POST</code>. It is read-only and covers 18 public FDA food ingredient and food-contact inventories.</p>
<h2>Endpoint</h2>
<p><code>{html.escape(_site_url())}/mcp</code> (Streamable HTTP). Opening this address in a browser shows this page; MCP clients use <code>POST</code>.</p>
<h2>MCP client config</h2>
<pre tabindex="0" role="region" aria-label="MCP client configuration example"><code>{cfg}</code></pre>
<p>The key is optional. Without a key, each IP address gets 30 tool calls a day. A <a href="/#free-key">free key</a> allows 1,000 calls a month. Each <code>tools/call</code> counts as one call. One key works for both the MCP server and the <a href="/docs/">REST API</a>.</p>
<h2>Tools</h2>
<div class="tw"><table class="t"><caption>Tools on this MCP server</caption><thead><tr><th scope="col">Tool</th><th scope="col">What it does</th></tr></thead><tbody>{rows}</tbody></table></div>
<p>The same server also runs locally over stdio. Setup details are in the <a href="/docs/">API docs</a> and the <a href="/#quickstart">quick start</a>. Plans are on the <a href="/billing/plans/">plans page</a>.</p>
<p class="note">Listed on Glama: <a href="{self.GLAMA_CONNECTOR}">Label Clerk MCP connector</a>.</p>
</div></div>"""
        return self._send(200, self._shell("MCP server | " + brand.NAME + " (unofficial)", "Hosted Streamable HTTP MCP endpoint for 18 public FDA food ingredient and food-contact inventories: endpoint, MCP client config, tools and limits.", body, "/mcp"),
                          "text/html; charset=utf-8", {"Cache-Control": "no-store", "Vary": "Accept"})

    def billing_success(self, session_id):
        import html
        key = billing.take_reveal(session_id) if re.fullmatch(r"cs_[A-Za-z0-9_]{10,200}", session_id) else None
        if key:
            msg = ("<h1>You are subscribed</h1><p>Your API key is shown once. Copy it now and keep it private:</p><p><code id=key>%s</code></p>"
                   "<p>Send it as <code>Authorization: Bearer YOUR_KEY</code> or <code>X-API-Key</code>. Manage or cancel your plan any time at <a href='/billing/manage/'>labelclerk.com/billing/manage/</a>. "
                   "Lost it? Email hello@labelclerk.com and I will issue a new one.</p>" % html.escape(key))
        else:
            msg = ("<h1>Thanks</h1><p>If you just paid, your key can take up to a minute to appear: refresh this page. If you already had a key, it is active again on your new plan. "
                   "A key is only shown once. Questions: hello@labelclerk.com.</p>")
        page = ("<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><meta name=robots content=noindex>"
                "<title>Subscription</title><main style='font:16px/1.5 system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem'>%s</main></html>" % msg)
        return self._send(200, page, "text/html; charset=utf-8", {"Cache-Control": "no-store"})

    def billing_page(self, which):
        """Server-rendered, JavaScript-free pages that exist only while BILLING_ENABLED is on: /billing/plans/ (Checkout buttons) and /billing/manage/ (portal)."""
        import html
        if which == "plans":
            cards = []
            for plan, lbl, price, calls in billing.monthly_plans():
                amount = price.replace(" per month", "")
                extra = ('<li>10,000 calls a month</li><li>Up to 120 calls a minute</li><li>FDA change webhooks (up to 5 endpoints)</li><li>Commercial use</li><li>Email support</li>' if plan == "pro" else
                         '<li>50,000 calls a month</li><li>Up to 300 calls a minute</li><li>FDA change webhooks (up to 20 endpoints)</li><li>Everything in Pro</li><li>CSV export of every inventory</li>')
                cards.append('<div class="tier"><h2>%s</h2><p class="price">%s<small> a month</small></p><p class="sub">Billed monthly, cancel any time</p><ul>%s</ul>'
                             "<form class='cta' method=post action='/api/billing/checkout'><input type=hidden name=plan value='%s'><input type=hidden name=interval value=month>"
                             '<button class="btn" type=submit>Subscribe to %s<span class="sr"> (%s, opens Stripe Checkout)</span></button></form></div>'
                             % (html.escape(lbl), html.escape(amount), extra, plan, html.escape(lbl), html.escape(price)))
            free = ('<div class="tier"><h2>Free</h2><p class="price">$0</p><p class="sub">For trying it out and personal projects</p>'
                    '<ul><li>1,000 calls a month with a free key</li><li>No key: 30 calls a day per IP address</li><li>Up to 30 calls a minute</li><li>All 18 inventories, letter links and parsed fields</li><li>REST API and MCP</li></ul>'
                    '<p class="cta"><a class="btn ghost" href="/#free-key">Get a free key</a></p></div>')
            grid = '<div class="tiers tiers3">' + free + "".join(cards) + "</div>"
            if not cards:
                grid += "<p>No paid plan is available right now.</p>"
            body = ('<div class="wrap"><div class="page"><h1>Plans</h1><p>One key works for both the read-only REST API and the MCP server, across all 18 FDA food ingredient and packaging inventories, including the parsed FDA GRAS response letters. Each API request or MCP tool call counts as one call. Prices are in US dollars.</p>'
                    + grid +
                    '<p>After Stripe Checkout, your paid API key is shown once on the confirmation page. You can manage or cancel your plan any time at <a href="/billing/manage/">Manage billing</a>.</p>'
                    '<p>Plans renew monthly until you cancel. Payment is handled by Stripe; Label Clerk never sees your card. Free keys are for evaluation and personal projects; commercial use needs Pro or Team. See the <a href="/terms/">Terms</a> and <a href="/privacy/">Privacy Policy</a>, or compare all plans on the <a href="/#pricing">home page</a>. Questions: <a href="mailto:hello@labelclerk.com">hello@labelclerk.com</a>.</p></div></div>')
            return self._send(200, self._shell("Plans | Label Clerk", "Label Clerk plans: Free ($0), Pro ($29 a month) and Team ($79 a month) for the REST API and MCP server.", body, "/billing/plans/", noindex=True),
                              "text/html; charset=utf-8", {"Cache-Control": "no-store"})
        body = ('<div class="wrap"><div class="page"><h1>Manage billing</h1><p>Paste your API key to open the Stripe billing portal, where you can cancel, change plan, update your card and download invoices.</p>'
                "<form class='wl' method=post action='/api/billing/portal'><p><label for=k>API key</label><br><input id=k name=api_key type=password autocomplete=off required></p>"
                '<p><button class="btn" type=submit>Open billing portal</button></p></form></div></div>')
        return self._send(200, self._shell("Manage billing | Label Clerk", "Manage your Label Clerk subscription.", body, "/billing/manage/", noindex=True), "text/html; charset=utf-8", {"Cache-Control": "no-store"})

    @staticmethod
    def _allowed_params(path):
        if path == "/v1/substances":
            return {"q", "name", "cas", "grn", "dataset", "notifier", "status", "date_from", "date_to", "date_field", "sort", "limit", "offset", "include_ndi"}
        if path == "/v1/changes":
            return {"since", "dataset", "limit", "detail", "cas", "grn", "entity_type", "change", "offset"}
        if re.fullmatch(r"/v1/gras/[^/]+", path):
            return {"include_letter_text"}
        if path == "/v1/ndi":
            return {"q", "ingredient", "name", "firm", "ndin", "submitted_from", "submitted_to", "response_from", "response_to", "sort", "limit", "offset"}
        if path == "/v1/state-laws":
            return {"state", "jurisdiction", "cas", "q", "effective_before", "effective_after", "limit", "offset"}
        if path == "/v1/catalysts":
            return {"jurisdiction", "cas", "date_from", "date_to", "limit"}
        return set()

    def api(self, path, qs):
        lim = self._limit()
        if not lim:
            return
        info, hdr = lim
        try:
            allowed = self._allowed_params(path)
            unknown = sorted(set(qs) - allowed)
            if unknown:   # an unrecognized filter must never fall through to an unfiltered result
                raise ValueError("Unknown parameter(s): %s. Valid parameters here: %s." % (", ".join(unknown), ", ".join(sorted(allowed)) or "none"))
            m = re.fullmatch(r"/v1/records/([^/]+)/([^/]+)(/documents)?", path)
            if path == "/v1/substances":
                data = store.search(q=qs.get("q"), name=qs.get("name"), cas=qs.get("cas"), grn=qs.get("grn"), dataset=qs.get("dataset"), notifier=qs.get("notifier"),
                                    status=qs.get("status"), date_from=qs.get("date_from"), date_to=qs.get("date_to"), date_field=qs.get("date_field", "decision"),
                                    sort=qs.get("sort", "relevance"), limit=qs.get("limit", 20), offset=qs.get("offset", 0))
                if str(qs.get("include_ndi", "")).lower() in ("1", "true", "yes"):
                    data = dict(data)
                    data["ndi_notifications"] = store.ndi_for_query(q=qs.get("q"), name=qs.get("name"))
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
                ndi_entry = store.ndi_dataset_entry()
                if ndi_entry:
                    data["related_datasets"] = [ndi_entry]
            elif path == "/v1/changes":
                data = store.recent_changes(
                    since=qs.get("since"), dataset=qs.get("dataset"), limit=qs.get("limit", 50),
                    detail=qs.get("detail"), cas=qs.get("cas"), grn=qs.get("grn"),
                    entity_type=qs.get("entity_type"), change=qs.get("change"), offset=qs.get("offset", 0),
                )
            elif path == "/v1/webhooks":
                if info["tier"] not in webhooks.PAID_TIERS:
                    return self._send(403, {"error": "FDA change webhooks are available on the Pro ($29/mo) and Team ($79/mo) plans. Upgrade at /billing/plans/.", "plans_url": "/billing/plans/", "meta": store.meta()}, headers=hdr)
                raw_key = self._key()
                data = {"webhooks": webhooks.list_webhooks(keys.h(raw_key)), "limit": webhooks.PAID_TIERS[info["tier"]]}
            elif re.fullmatch(r"/v1/substances/[^/]+", path):
                sid = path.split("/", 3)[3]
                from urllib.parse import unquote
                data = store.substance_by_id(unquote(sid))
            elif path == "/v1/ndi":
                data = store.ndi_search(
                    q=qs.get("q"), ingredient=qs.get("ingredient"), name=qs.get("name"), firm=qs.get("firm"), ndin=qs.get("ndin"),
                    submitted_from=qs.get("submitted_from"), submitted_to=qs.get("submitted_to"),
                    response_from=qs.get("response_from"), response_to=qs.get("response_to"),
                    sort=qs.get("sort", "ndin_asc"), limit=qs.get("limit", 50), offset=qs.get("offset", 0),
                )
            elif re.fullmatch(r"/v1/ndi/[^/]+", path):
                from urllib.parse import unquote
                data = store.ndi_get(unquote(path.split("/", 3)[3]))
                if data is None:
                    return self._send(404, {"error": "NDIN %s is not on FDA's NDIN list (content current as of %s). Some NDIN numbers are not listed, and recent notifications may not yet be posted."
                                            % (unquote(path.split("/", 3)[3]), store.ndi_source_block().get("content_current_as_of_display") or "unknown date"),
                                            "meta": store.meta()}, headers=hdr)
            elif path == "/v1/state-laws":
                data = store.state_laws(
                    state=qs.get("state"), jurisdiction=qs.get("jurisdiction"), cas=qs.get("cas"),
                    q=qs.get("q"), effective_before=qs.get("effective_before"), effective_after=qs.get("effective_after"),
                    limit=qs.get("limit", 100), offset=qs.get("offset", 0),
                )
            elif path == "/v1/catalysts":
                data = store.catalysts(
                    jurisdiction=qs.get("jurisdiction"), cas=qs.get("cas"),
                    date_from=qs.get("date_from"), date_to=qs.get("date_to"), limit=qs.get("limit", 50),
                )
            elif path == "/v1/alerts":
                if info["tier"] not in alerts.PAID_TIERS:
                    return self._send(403, {"error": "Email change alerts require a Pro ($29/mo) or Team ($79/mo) plan. Upgrade at /billing/plans/.", "plans_url": "/billing/plans/", "meta": store.meta()}, headers=hdr)
                raw_key = self._key()
                data = {"alerts": alerts.list_alerts(keys.h(raw_key)), "limit": alerts.PAID_TIERS[info["tier"]]}
            elif re.fullmatch(r"/v1/export/[^/]+\.csv", path):
                if info["tier"] != "bulk":
                    return self._send(403, {"error": "Bulk CSV export is part of the Team plan ($79/mo; see labelclerk.com/billing/plans/).", "meta": store.meta()}, headers=hdr)
                ds = path.split("/")[3][:-4]
                if ds == store.NDI_DATASET:
                    rows = store.ndi_export_rows()
                    buf = io.StringIO(); buf.write("# " + store.DISCLAIMER + " " + "; ".join(store.ndi_caveats(store.ndi_source_block().get("content_current_as_of_display"))) + "\n")
                    w = csv.DictWriter(buf, fieldnames=store.NDI_COLS); w.writeheader(); w.writerows(rows)
                    return self._send(200, buf.getvalue(), "text/csv; charset=utf-8", hdr)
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
        if path == "/v1/webhooks" or re.fullmatch(r"/v1/webhooks/\d+/test", path):
            return self.webhooks_post(path)
        if path == "/v1/alerts" or re.fullmatch(r"/v1/alerts/\d+/test", path):
            return self.alerts_post(path)
        if path == "/api/keys/free":
            return self.free_key_post()
        if path.rstrip("/") == "/alerts/unsubscribe":
            try:
                raw = self._body(20000)
                form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
            except ValueError:
                form = {}
            qs = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            if form.get("token"):
                qs["token"] = form["token"]
            return self.alerts_unsubscribe(qs, confirm=True)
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

    def free_key_post(self):
        """Self-serve free key. JSON in -> JSON out (the site's script). Plain form post -> a small HTML page (works without JavaScript)."""
        try:
            raw = self._body(20000)
            is_json = "json" in (self.headers.get("Content-Type") or "")
            d = json.loads(raw or b"{}") if is_json else {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            if not isinstance(d, dict):
                raise ValueError("bad body")
        except ValueError:
            return self._send(400, {"ok": False, "error": "Could not read the form."})
        nostore = {"Cache-Control": "no-store"}

        def out(code, ok, msg, key=None):
            if is_json:
                return self._send(code, {"ok": ok, "error": None if ok else msg, "key": key, "message": msg if ok else None}, headers=nostore)
            import html
            body = ("<h1>Your free API key</h1><p>Shown once. Copy it now and keep it private:</p><p><code>%s</code></p><p>%s</p>" % (html.escape(key), html.escape(msg))) if ok else \
                   ("<h1>No key issued</h1><p>%s</p><p><a href='/#free-key'>Back to the form</a></p>" % html.escape(msg))
            return self._send(code, "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><meta name=robots content=noindex><title>Free API key</title>"
                              "<main style='font:16px/1.5 system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem'>%s</main></html>" % body, "text/html; charset=utf-8", nostore)

        if d.get("website"):  # honeypot: look successful, issue nothing
            return out(200, True, "Check your details and try again if you did not get a key.", "")
        if str(d.get("agree", "")).lower() not in ("1", "true", "on", "yes"):
            return out(400, False, "Please agree to the Terms of Service and Privacy Policy to get a key.")
        status, key = keys.signup_free(str(d.get("email") or ""), self._ip())
        if status == "ok":
            return out(200, True, "Send it as 'Authorization: Bearer YOUR_KEY' or 'X-API-Key'. Free keys get 1,000 calls a month.", key)
        if status == "exists":
            return out(409, False, "That email address already has a free key. Keys are shown only once; email hello@labelclerk.com and I will help.")
        if status == "ip_limit":
            return out(429, False, "Too many key requests from your network today. Try again tomorrow, or email hello@labelclerk.com.")
        return out(400, False, "That email address does not look right. Check it for typos and try again.")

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
            form = "json" not in (self.headers.get("Content-Type") or "") and bool(raw)       # the /billing/manage/ form posts the key in the body
            k = self._key() or ({k_: v[0] for k_, v in parse_qs(raw.decode("utf-8", "replace")).items()}.get("api_key", "").strip() if form else None)
            if not k or not keys.lookup(k):
                return self._send(401, {"error": "Send your API key to open your billing portal."})
            try:
                url = billing.create_portal(k)
                return self._send(303, b"", "text/plain", {"Location": url, "Cache-Control": "no-store"}) if form else self._send(200, {"url": url})
            except LookupError as e:
                return self._send(404, {"error": str(e)})
            except RuntimeError as e:
                return self._send(502, {"error": "Billing is unavailable right now."})
        return self._send(404, {"error": "Not found"})

    def webhooks_post(self, path):
        lim = self._limit()
        if not lim:
            return
        info, hdr = lim
        if info["tier"] not in webhooks.PAID_TIERS:
            return self._send(403, {"error": "FDA change webhooks are available on the Pro ($29/mo) and Team ($79/mo) plans. Upgrade at /billing/plans/.", "plans_url": "/billing/plans/", "meta": store.meta()}, headers=hdr)
        key_hash = keys.h(self._key())
        m_test = re.fullmatch(r"/v1/webhooks/(\d+)/test", path)
        if m_test:
            wh_id = int(m_test.group(1))
            res = webhooks.send_test_ping(key_hash, wh_id)
            if res is None:
                return self._send(404, {"error": "Webhook not found.", "meta": store.meta()}, headers=hdr)
            res["meta"] = store.meta()
            return self._send(200, res, headers=hdr)
        try:
            raw = self._body(50000)
            d = json.loads(raw or b"{}")
            if not isinstance(d, dict):
                raise ValueError("JSON body must be an object.")
        except ValueError as e:
            return self._send(400, {"error": "Invalid JSON body: %s" % e, "meta": store.meta()}, headers=hdr)
        allowed_fields = {"url", "datasets", "cas", "grn"}
        unknown = sorted(set(d) - allowed_fields)
        if unknown:
            return self._send(400, {"error": "Unknown field(s): %s. Valid fields: url, datasets, cas, grn." % ", ".join(unknown), "meta": store.meta()}, headers=hdr)
        if not d.get("url"):
            return self._send(400, {"error": "Field 'url' is required.", "meta": store.meta()}, headers=hdr)
        try:
            wh = webhooks.create_webhook(
                key_hash, info["tier"], d.get("url"),
                datasets=d.get("datasets"), cas=d.get("cas"), grn=d.get("grn"),
            )
        except PermissionError as e:
            return self._send(403, {"error": str(e), "plans_url": "/billing/plans/", "meta": store.meta()}, headers=hdr)
        except ValueError as e:
            return self._send(400, {"error": str(e), "meta": store.meta()}, headers=hdr)
        hdr["Cache-Control"] = "no-store"
        return self._send(201, {"webhook": wh, "note": "Save this signing secret now; it is shown only once.", "meta": store.meta()}, headers=hdr)

    def alerts_post(self, path):
        lim = self._limit()
        if not lim:
            return
        info, hdr = lim
        if info["tier"] not in alerts.PAID_TIERS:
            return self._send(403, {"error": "Email change alerts require a Pro ($29/mo) or Team ($79/mo) plan. Upgrade at /billing/plans/.", "plans_url": "/billing/plans/", "meta": store.meta()}, headers=hdr)
        key_hash = keys.h(self._key())
        m_test = re.fullmatch(r"/v1/alerts/(\d+)/test", path)
        if m_test:
            alert_id = int(m_test.group(1))
            res = alerts.send_test_alert(key_hash, alert_id)
            if res is None:
                return self._send(404, {"error": "Alert subscription not found.", "meta": store.meta()}, headers=hdr)
            res["meta"] = store.meta()
            return self._send(200, res, headers=hdr)
        try:
            raw = self._body(50000)
            d = json.loads(raw or b"{}")
            if not isinstance(d, dict):
                raise ValueError("JSON body must be an object.")
        except ValueError as e:
            return self._send(400, {"error": "Invalid JSON body: %s" % e, "meta": store.meta()}, headers=hdr)
        allowed_fields = {"email", "cadence", "datasets", "cas_numbers", "grn_numbers", "states", "include_catalysts"}
        unknown = sorted(set(d) - allowed_fields)
        if unknown:
            return self._send(400, {"error": "Unknown field(s): %s. Valid fields: %s." % (", ".join(unknown), ", ".join(sorted(allowed_fields))), "meta": store.meta()}, headers=hdr)
        if not d.get("email"):
            return self._send(400, {"error": "Field 'email' is required.", "meta": store.meta()}, headers=hdr)
        try:
            sub = alerts.create_alert(
                key_hash,
                info["tier"],
                d.get("email"),
                cadence=d.get("cadence", "weekly"),
                datasets=d.get("datasets"),
                cas_numbers=d.get("cas_numbers"),
                grn_numbers=d.get("grn_numbers"),
                states=d.get("states"),
                include_catalysts=d.get("include_catalysts", True),
            )
        except PermissionError as e:
            return self._send(403, {"error": str(e), "plans_url": "/billing/plans/", "meta": store.meta()}, headers=hdr)
        except ValueError as e:
            return self._send(400, {"error": str(e), "meta": store.meta()}, headers=hdr)
        return self._send(201, {"alert": sub, "meta": store.meta()}, headers=hdr)

    def do_DELETE(self):
        path = urlparse(self.path).path
        if path == "/mcp":
            return self._send(405, {"error": "Sessions are stateless here."}, headers={"Allow": "POST"})
        m_al = re.fullmatch(r"/v1/alerts/(\d+)", path)
        if m_al:
            lim = self._limit()
            if not lim:
                return
            info, hdr = lim
            if info["tier"] not in alerts.PAID_TIERS:
                return self._send(403, {"error": "Email change alerts require a Pro ($29/mo) or Team ($79/mo) plan. Upgrade at /billing/plans/.", "plans_url": "/billing/plans/", "meta": store.meta()}, headers=hdr)
            alert_id = int(m_al.group(1))
            ok = alerts.delete_alert(keys.h(self._key()), alert_id)
            if not ok:
                return self._send(404, {"error": "Alert subscription not found.", "meta": store.meta()}, headers=hdr)
            return self._send(200, {"deleted": True, "id": alert_id, "meta": store.meta()}, headers=hdr)
        m = re.fullmatch(r"/v1/webhooks/(\d+)", path)
        if m:
            lim = self._limit()
            if not lim:
                return
            info, hdr = lim
            if info["tier"] not in webhooks.PAID_TIERS:
                return self._send(403, {"error": "FDA change webhooks are available on the Pro ($29/mo) and Team ($79/mo) plans. Upgrade at /billing/plans/.", "plans_url": "/billing/plans/", "meta": store.meta()}, headers=hdr)
            wh_id = int(m.group(1))
            ok = webhooks.delete_webhook(keys.h(self._key()), wh_id)
            if not ok:
                return self._send(404, {"error": "Webhook not found.", "meta": store.meta()}, headers=hdr)
            return self._send(200, {"deleted": True, "id": wh_id, "meta": store.meta()}, headers=hdr)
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
