"""MCP server (JSON-RPC 2.0) for the FDA inventories. Transports: Streamable HTTP (mounted at /mcp by fdaapi.server) and stdio.
stdio:  python3 -m fdaapi.mcp
"""
import json, os, sys, urllib.error, urllib.parse, urllib.request
from . import store, brand

SERVER_INFO = {"name": brand.SLUG, "title": brand.NAME + ": FDA food ingredient & packaging inventories (unofficial)", "version": "0.3.0"}
SUPPORTED = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
INSTRUCTIONS = (brand.NAME + ". Read-only access to 18 public U.S. FDA food ingredient and packaging inventories (GRAS notices, food contact notifications, "
                "substances added to food, color additives, 21 CFR indirect additives, SCOGS, TOR and more), plus extracted FDA GRAS response-letter text. "
                + store.DISCLAIMER + " Cite the source_url in answers. "
                "Limits: without a key, 30 tool calls a day per IP address; a free key (get one at https://labelclerk.com/#free-key) allows 1,000 calls a month. "
                "Send the key as 'Authorization: Bearer <key>'. Each tools/call counts as one call.")
RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}


# Dataset names used in tool schemas when there is no local database (e.g. a fresh clone run in a directory listing or sandbox).
FALLBACK_DATASETS = ["AnimalCellCultureFoods", "CEDI", "ColorAdditives", "ENV-FCN", "FAP-CAP", "FCN", "FCN-no-longer-effective", "FinalRules",
                     "FoodSubstances", "GRASNotices", "GenomeEditedPlants", "IndirectAdditives", "NewPlantVarietyConsultations",
                     "NewProteinConsultations", "Postmarket", "RecycledPlastics", "SCOGS", "TOR"]
REMOTE_BASE = os.environ.get("LABELCLERK_REMOTE_URL", "https://labelclerk.com").rstrip("/")


def local_db_available():
    return store.DB_PATH.is_file()


def tools():
    ds = store.dataset_names() if local_db_available() else FALLBACK_DATASETS
    return [
        {"name": "search_substances", "title": "Search substances",
         "description": "Search all 18 FDA food inventories (16k+ records) by free text, name, CAS number, GRAS notice number, dataset, notifier, FDA status or date range. "
                        "Returns matching records with dataset, record_id, name, CAS, notifier, dates, FDA status/response, intended use and FDA source links. "
                        "Use get_record or get_gras_notice for full detail. Example: {\"cas\": \"57-50-1\"} or {\"query\": \"lactase\", \"dataset\": \"GRASNotices\"}.",
         "inputSchema": {"type": "object", "properties": {
             "query": {"type": "string", "description": "Free text matched against name, other names, notifier, exact CAS or exact record id."},
             "name": {"type": "string", "description": "Substring of substance name or synonym."},
             "cas": {"type": "string", "description": "Exact CAS Registry Number, e.g. 57-50-1."},
             "grn": {"type": "string", "description": "GRAS notice number, e.g. 1232 or 'GRN 001232'."},
             "dataset": {"type": "string", "description": "One dataset or a comma-separated list. Valid: " + ", ".join(ds)},
             "notifier": {"type": "string", "description": "Substring of the notifier/company name."},
             "status": {"type": "string", "description": "Substring of FDA's status/response, e.g. 'no questions', 'ceased'."},
             "date_from": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "date_to": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "date_field": {"type": "string", "enum": ["decision", "received"], "default": "decision"},
             "sort": {"type": "string", "enum": ["relevance", "date_desc", "date_asc", "name"], "default": "relevance"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
             "offset": {"type": "integer", "minimum": 0, "default": 0},
             "include_ndi": {"type": "boolean", "default": False, "description": "Also return a separate ndi_notifications block of matches from FDA's NDIN list (dietary supplements only). Off by default, so food searches stay food-only."}}, "additionalProperties": False},
         "annotations": RO},
        {"name": "get_record", "title": "Get one inventory record",
         "description": "Full detail of one record: unified fields, every original column FDA publishes for it, linked documents (letters, notices, decisions) and, for GRAS notices, extracted letter fields. "
                        "Needs dataset + record_id exactly as returned by search_substances.",
         "inputSchema": {"type": "object", "properties": {
             "dataset": {"type": "string", "enum": ds}, "record_id": {"type": "string"},
             "include_original_fields": {"type": "boolean", "default": True}}, "required": ["dataset", "record_id"], "additionalProperties": False},
         "annotations": RO},
        {"name": "get_gras_notice", "title": "Get a GRAS notice",
         "description": "One GRAS notice by number: substance, notifier, dates, FDA's response, intended use, links to the notice and FDA's response letter, and parsed letter fields "
                        "(letter date, response type such as 'no questions' / 'ceased to evaluate' / 'insufficient basis', intended use, conditions/limits). "
                        "Set include_letter_text to get FDA's letter text (public domain). Letters for GRN 1-582 are link-only (FDA web archive).",
         "inputSchema": {"type": "object", "properties": {
             "grn": {"type": "string", "description": "e.g. 1232 or 'GRN 001232'"},
             "include_letter_text": {"type": "boolean", "default": False},
             "max_chars": {"type": "integer", "minimum": 500, "maximum": 100000, "default": 20000}}, "required": ["grn"], "additionalProperties": False},
         "annotations": RO},
        {"name": "list_datasets", "title": "List datasets",
         "description": "The 18 FDA inventories covered, with record counts, FDA's 'page last updated' date, when this copy was fetched, and the FDA source URL. Call this to learn valid dataset names. Also lists related_datasets, such as FDA's NDIN list (dietary supplements), when loaded.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}, "annotations": RO},
        {"name": "recent_changes", "title": "Recent changes",
         "description": "Records and FDA GRAS response letters added, changed or removed between data refreshes, plus the 10 most recent GRAS decisions by FDA closure date. Pass detail='fields' for field-level diffs (field, old_val, new_val, source_url, as_of_date) from the append-only change ledger. Includes changes to FDA's NDIN list (dataset NDINotifications, entity_type ndi_notification) when a refresh of that list differs from the previous copy.",
         "inputSchema": {"type": "object", "properties": {
             "since": {"type": "string", "description": "ISO date/time (UTC), e.g. 2026-12-01"},
             "dataset": {"type": "string", "enum": ds},
             "detail": {"type": "string", "enum": ["summary", "fields"], "description": "Pass 'fields' for field-level diffs from change_events."},
             "cas": {"type": "string", "description": "Exact CAS Registry Number, e.g. 57-50-1."},
             "grn": {"type": "string", "description": "GRAS notice number, e.g. 1232 or 'GRN 001232'."},
             "entity_type": {"type": "string", "enum": ["substance", "letter", "document", "dataset", "state_law", "ndi_notification"]},
             "change": {"type": "string", "enum": ["added", "changed", "removed"]},
             "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
             "offset": {"type": "integer", "minimum": 0, "default": 0}}, "additionalProperties": False},
         "annotations": RO},
        {"name": "search_ndi_notifications", "title": "Search FDA NDI notifications",
         "description": "Search FDA's public list of New Dietary Ingredient Notifications (NDINs), 1995 to present. Dietary supplements only: these are not conventional food records and not GRAS notices, and they are kept separate from search_substances. "
                        "Returns NDIN number, ingredient name, firm, submission date, FDA response date and FDA's own regulations.gov link, with FDA's 'content current as of' date and caveats. "
                        "FDA's list does not show FDA's response outcome, and an FDA acknowledgment is not a safety finding. Recent notifications may be missing because of FDA's 90-day confidentiality period and batched posting, so absence does not mean no notification was filed. "
                        "Example: query 'nicotinamide mononucleotide', or ndin 1444.",
         "inputSchema": {"type": "object", "properties": {
             "query": {"type": "string", "description": "Free text over ingredient name, firm or report number; or an NDIN number such as 1444 or 'NDIN 1444'."},
             "ingredient": {"type": "string", "description": "Ingredient name substring."},
             "firm": {"type": "string", "description": "Firm (submitter) substring."},
             "ndin": {"type": "string", "description": "NDIN number, e.g. 1444."},
             "submitted_from": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "submitted_to": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "response_from": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "response_to": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "sort": {"type": "string", "enum": ["ndin_asc", "ndin_desc", "response_desc", "response_asc", "submission_desc", "submission_asc", "name"], "default": "ndin_asc"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
             "offset": {"type": "integer", "minimum": 0, "default": 0}}, "additionalProperties": False},
         "annotations": RO},
        {"name": "get_ndi_notification", "title": "Get one FDA NDI notification",
         "description": "One notification from FDA's NDIN list by number, with FDA's own regulations.gov link (stored verbatim; for NDIN 1-537 it can use an older report number), data-quality notes, FDA's 'content current as of' date and caveats. "
                        "Dietary supplements only. FDA's list does not show FDA's response outcome; an FDA acknowledgment is not a safety finding. Cite results as: FDA's NDIN list (content current as of <date>) shows NDIN <n> ...",
         "inputSchema": {"type": "object", "properties": {
             "ndin": {"type": "string", "description": "NDIN number, e.g. 1444 or 'NDIN 1444'."}}, "required": ["ndin"], "additionalProperties": False},
         "annotations": RO},
        {"name": "list_state_laws", "title": "List US state food-additive laws",
         "description": "Enacted US state food-additive statutes and effective dates linked by CAS number to FDA substance records, with explicit status_as_of date and primary .gov legislative source URLs.",
         "inputSchema": {"type": "object", "properties": {
             "state": {"type": "string", "description": "State name or 2-letter code, e.g. CA, California, VA, WV, TX, LA."},
             "cas": {"type": "string", "description": "Exact CAS Registry Number, e.g. 16423-68-0."},
             "query": {"type": "string", "description": "Free text over substance name, bill number, or summary."},
             "effective_before": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "effective_after": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
             "offset": {"type": "integer", "minimum": 0, "default": 0}}, "additionalProperties": False},
         "annotations": RO},
        {"name": "upcoming_catalysts", "title": "Upcoming regulatory catalysts",
         "description": "Upcoming and recent federal FDA and US state food-additive milestone dates (such as Jan 1 CA AB 418, Jan 8 FDA GRAS comment deadline, Jan 15 FDA Red No. 3 revocation) with status_as_of date and official .gov citations.",
         "inputSchema": {"type": "object", "properties": {
             "jurisdiction": {"type": "string", "description": "Jurisdiction filter, e.g. California or Federal."},
             "cas": {"type": "string", "description": "Exact CAS Registry Number, e.g. 16423-68-0."},
             "date_from": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "date_to": {"type": "string", "description": "YYYY, YYYY-MM or YYYY-MM-DD (inclusive)."},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}}, "additionalProperties": False},
         "annotations": RO},
    ]


def _remote_get(path, params=None):
    """GET the hosted REST API; returns parsed JSON. Raises LookupError for 404 and ValueError for 400."""
    qs = {k: ("1" if v is True else "0" if v is False else str(v)) for k, v in (params or {}).items() if v is not None}
    url = REMOTE_BASE + path + ("?" + urllib.parse.urlencode(qs) if qs else "")
    req = urllib.request.Request(url, headers={"User-Agent": "labelclerk-mcp-stdio/" + SERVER_INFO["version"], "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error") or str(e)
        except Exception:
            msg = str(e)
        if e.code == 404:
            raise LookupError(msg)
        if e.code == 400:
            raise ValueError(msg)
        raise RuntimeError("Hosted API %s returned HTTP %s: %s" % (REMOTE_BASE, e.code, msg))
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError("No local database at %s, and the hosted API %s could not be reached (%s). "
                           "Build the database with 'python3 run_pipeline.py all', or use the hosted endpoint %s/mcp."
                           % (store.DB_PATH, REMOTE_BASE, e, REMOTE_BASE))


def call_tool_remote(name, a):
    """Answer a tool call from the hosted REST API when this copy has no local database."""
    q = urllib.parse.quote
    if name == "search_substances":
        data = _remote_get("/v1/substances", {"q": a.get("query"), "name": a.get("name"), "cas": a.get("cas"), "grn": a.get("grn"),
                                             "dataset": a.get("dataset"), "notifier": a.get("notifier"), "status": a.get("status"),
                                             "date_from": a.get("date_from"), "date_to": a.get("date_to"), "date_field": a.get("date_field"),
                                             "sort": a.get("sort"), "limit": a.get("limit"), "offset": a.get("offset"),
                                             "include_ndi": a.get("include_ndi")})
    elif name == "get_record":
        data = _remote_get("/v1/records/%s/%s" % (q(str(a.get("dataset", "")), safe=""), q(str(a.get("record_id", "")), safe="")))
        if not a.get("include_original_fields", True):
            data.pop("original_fields", None)
    elif name == "get_gras_notice":
        g = store.norm_grn(a.get("grn"))
        if g is None:
            raise ValueError("grn must contain a number, e.g. 1232 or GRN 001232")
        data = _remote_get("/v1/gras/%s" % g, {"include_letter_text": bool(a.get("include_letter_text"))})
        if a.get("include_letter_text"):
            mc = int(a.get("max_chars", 20000))
            for lt in data.get("letters") or []:
                txt = lt.get("text") or ""
                if len(txt) > mc:
                    lt["text"] = txt[:mc]; lt["text_truncated"] = True
    elif name == "search_ndi_notifications":
        data = _remote_get("/v1/ndi", {
            "q": a.get("query"), "ingredient": a.get("ingredient"), "firm": a.get("firm"), "ndin": a.get("ndin"),
            "submitted_from": a.get("submitted_from"), "submitted_to": a.get("submitted_to"),
            "response_from": a.get("response_from"), "response_to": a.get("response_to"),
            "sort": a.get("sort"), "limit": a.get("limit"), "offset": a.get("offset"),
        })
    elif name == "get_ndi_notification":
        data = _remote_get("/v1/ndi/%s" % q(str(a.get("ndin", "")), safe=""))
    elif name == "list_datasets":
        data = _remote_get("/v1/datasets")
    elif name == "recent_changes":
        data = _remote_get("/v1/changes", {
            "since": a.get("since"), "dataset": a.get("dataset"), "detail": a.get("detail"),
            "cas": a.get("cas"), "grn": a.get("grn"), "entity_type": a.get("entity_type"),
            "change": a.get("change"), "limit": a.get("limit"), "offset": a.get("offset"),
        })
    elif name == "list_state_laws":
        data = _remote_get("/v1/state-laws", {
            "state": a.get("state"), "cas": a.get("cas"), "q": a.get("query"),
            "effective_before": a.get("effective_before"), "effective_after": a.get("effective_after"),
            "limit": a.get("limit"), "offset": a.get("offset"),
        })
    elif name == "upcoming_catalysts":
        data = _remote_get("/v1/catalysts", {
            "jurisdiction": a.get("jurisdiction"), "cas": a.get("cas"),
            "date_from": a.get("date_from"), "date_to": a.get("date_to"), "limit": a.get("limit"),
        })
    else:
        raise KeyError(name)
    return data


def call_tool(name, a):
    a = a or {}
    if not isinstance(a, dict):
        raise ValueError("arguments must be a JSON object")
    schema = next((t["inputSchema"] for t in tools() if t["name"] == name), None)
    if schema is not None:
        if name in ("search_substances", "search_ndi_notifications") and "q" in a and "query" not in a:   # common slip: accept q as an alias of query
            a = dict(a); a["query"] = a.pop("q")
        unknown = sorted(set(a) - set(schema["properties"]))
        if unknown:   # never ignore a filter we don't understand: that would return unfiltered records
            raise ValueError("Unknown argument(s): %s. Valid arguments for %s: %s." % (", ".join(map(str, unknown)), name, ", ".join(schema["properties"]) or "none"))
    if not local_db_available():
        return call_tool_remote(name, a)
    if name == "search_substances":
        data = store.search(q=a.get("query"), name=a.get("name"), cas=a.get("cas"), grn=a.get("grn"), dataset=a.get("dataset"),
                            notifier=a.get("notifier"), status=a.get("status"), date_from=a.get("date_from"), date_to=a.get("date_to"),
                            date_field=a.get("date_field", "decision"), sort=a.get("sort", "relevance"), limit=a.get("limit", 20), offset=a.get("offset", 0))
        if a.get("include_ndi") in (True, "true", "1", 1):
            data = dict(data)
            data["ndi_notifications"] = store.ndi_for_query(q=a.get("query"), name=a.get("name"))
    elif name == "search_ndi_notifications":
        data = store.ndi_search(
            q=a.get("query"), ingredient=a.get("ingredient"), firm=a.get("firm"), ndin=a.get("ndin"),
            submitted_from=a.get("submitted_from"), submitted_to=a.get("submitted_to"),
            response_from=a.get("response_from"), response_to=a.get("response_to"),
            sort=a.get("sort", "ndin_asc"), limit=a.get("limit", 50), offset=a.get("offset", 0),
        )
    elif name == "get_ndi_notification":
        data = store.ndi_get(a.get("ndin"))
        if data is None:
            raise LookupError("NDIN %s is not on FDA's NDIN list (content current as of %s). Some NDIN numbers are not listed, and recent notifications may not yet be posted."
                              % (a.get("ndin"), store.ndi_source_block().get("content_current_as_of_display") or "unknown date"))
    elif name == "get_record":
        data = store.record(a.get("dataset", ""), str(a.get("record_id", "")), include_raw=a.get("include_original_fields", True))
        if data is None:
            raise LookupError("No record %s/%s. Use search_substances to find valid ids." % (a.get("dataset"), a.get("record_id")))
    elif name == "get_gras_notice":
        data = store.gras_notice(a.get("grn"), include_letter_text=bool(a.get("include_letter_text")), max_chars=int(a.get("max_chars", 20000)))
        if data is None:
            raise LookupError("No GRAS notice %s in FDA's inventory." % a.get("grn"))
    elif name == "list_datasets":
        data = {"datasets": store.datasets()}
        ndi_entry = store.ndi_dataset_entry()
        if ndi_entry:
            data["related_datasets"] = [ndi_entry]
    elif name == "recent_changes":
        data = store.recent_changes(
            since=a.get("since"), dataset=a.get("dataset"), limit=a.get("limit", 50),
            detail=a.get("detail"), cas=a.get("cas"), grn=a.get("grn"),
            entity_type=a.get("entity_type"), change=a.get("change"), offset=a.get("offset", 0),
        )
    elif name == "list_state_laws":
        data = store.state_laws(
            state=a.get("state"), cas=a.get("cas"), q=a.get("query"),
            effective_before=a.get("effective_before"), effective_after=a.get("effective_after"),
            limit=a.get("limit", 100), offset=a.get("offset", 0),
        )
    elif name == "upcoming_catalysts":
        data = store.catalysts(
            jurisdiction=a.get("jurisdiction"), cas=a.get("cas"),
            date_from=a.get("date_from"), date_to=a.get("date_to"), limit=a.get("limit", 50),
        )
    else:
        raise KeyError(name)
    if isinstance(data, dict):
        data = dict(data); data["meta"] = store.meta()
    return data


def handle(msg):
    """Handle one JSON-RPC message; returns a response dict, or None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        if isinstance(msg, dict) and ("result" in msg or "error" in msg):
            return None  # client response to a server request; we never send any
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None, "error": {"code": -32600, "message": "Invalid Request"}}
    mid, method, p = msg.get("id"), msg["method"], msg.get("params") or {}
    if mid is None:
        return None
    def ok(r):
        return {"jsonrpc": "2.0", "id": mid, "result": r}
    if method == "initialize":
        v = p.get("protocolVersion")
        return ok({"protocolVersion": v if v in SUPPORTED else SUPPORTED[0], "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": tools()})
    if method == "tools/call":
        name = p.get("name")
        if name not in {t["name"] for t in tools()}:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Unknown tool: %s" % name}}
        try:
            data = call_tool(name, p.get("arguments"))
            return ok({"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}], "structuredContent": data, "isError": False})
        except (ValueError, LookupError, RuntimeError) as e:
            return ok({"content": [{"type": "text", "text": "Error: %s" % e}], "isError": True})
    if method in ("resources/list",):
        return ok({"resources": []})
    if method in ("prompts/list",):
        return ok({"prompts": []})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found: %s" % method}}


def handle_payload(payload):
    if isinstance(payload, list):
        out = [r for r in (handle(m) for m in payload) if r is not None]
        return out or None
    return handle(payload)


def stdio():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            resp = handle_payload(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n"); sys.stdout.flush()


if __name__ == "__main__":
    stdio()
